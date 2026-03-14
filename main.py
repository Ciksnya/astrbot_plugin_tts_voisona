import asyncio
import aiohttp
import urllib.request
import base64
import os
import re
import json 
from datetime import datetime
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star, register, Context
from astrbot.api import AstrBotConfig, logger
import astrbot.api.message_components as Comp
from astrbot.api.provider import LLMResponse


@register("voisona_tts_auto", "Ciks", "Voisona TTS 配音调度插件", "1.1.0")
class VoisonaTTSAuto(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config
        
        # 用于防止后台 Task 被 Python GC 意外回收的强引用集合
        self._bg_tasks = set()
        
        # ========== 基础配置 ==========
        self.status_file = os.path.join(os.path.dirname(__file__), "run_status.json")
        status = self._load_run_status()
        self.enable = status["enable"]
        self.use_pseudo_chinese = status["use_pseudo_chinese"]
        self.text_reply_mode = status["text_reply_mode"]
        self.block_text = status.get("block_text", self.config.get("block_text", False))

        self.api_url = self.config.get("api_url", "http://localhost:32766/api/talk/v1/speech-syntheses")
        self.username = self.config.get("username", "")
        self.password = self.config.get("password", "")
        self.temp_dir = os.path.normpath(self.config.get("temp_dir", "data/temp_voices"))
        self.voice_name = self.config.get("voice_name", "tanaka-san_ja_JP (2.0.1)")

        self.trans_api_url = self.config.get("trans_api_url", "https://gcli2api-gjo1.onrender.com")
        self.trans_api_key = self.config.get("trans_api_key", "") 
        self.trans_model = self.config.get("trans_model", "gemini-3-flash-preview")
        self.persona_desc = self.config.get("persona_desc", "平时高冷，但被夸奖时会变得非常傲娇和害羞").strip()
        
        # ================= 读取开关与设定持久化缓存 =================
        self.auto_calculate_voice = self.config.get("auto_calculate_voice", True)
        self.cached_base_params = None
        self.cache_file = os.path.join(os.path.dirname(__file__), "persona_cache.json")
        
        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, 'r', encoding='utf-8') as f:
                    cache_data = json.load(f)
                    if cache_data.get("persona_desc") == self.persona_desc:
                        self.cached_base_params = cache_data.get("base_params")
                        logger.info(f"[VoisonaTTS] 从本地读取到 AI 自动推演的初始声线与底色。")
            except Exception as e:
                logger.debug(f"[VoisonaTTS] 读取本地声线缓存失败: {e}")
                
        # ========== 物理声线参数 ==========
        self.voice_alp = self.config.get("voice_alp", "0.00")
        self.voice_pitch = self.config.get("voice_pitch", "0.00")
        self.voice_huskiness = self.config.get("voice_huskiness", "0.00")
        self.voice_intonation = self.config.get("voice_intonation", "1.00")
        self.manual_base_speed = float(self.config.get("voice_base_speed", "1.00"))

        # ========== 心理底色锚点 ==========
        self.weight_neutral = self.config.get("weight_neutral", "1.00")
        self.weight_happy = self.config.get("weight_happy", "0.00")
        self.weight_shy = self.config.get("weight_shy", "0.00")
        self.weight_angry = self.config.get("weight_angry", "0.00")
        self.weight_sad = self.config.get("weight_sad", "0.00")

        # ========== 发音词典初始化 ==========
        self.pronunciation_file = os.path.join(os.path.dirname(__file__), "pronunciation.json")
        self.pronunciation_dict = {}
        self._load_pronunciation_dict_sync()       

        if not os.path.exists(self.temp_dir):
            os.makedirs(self.temp_dir)
            
        # 启动时抛入后台事件循环，避免阻塞初始化进程
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._auto_update_voice_schema_async())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass # 极少数情况下，如果初始化时还没有事件循环则跳过
    
    def _load_run_status(self):
        default_status = {
            "enable": True,
            "use_pseudo_chinese": False,
            "text_reply_mode": "LLM 原始回复",
            "block_text": False
        }
        if os.path.exists(self.status_file):
            try:
                with open(self.status_file, 'r', encoding='utf-8') as f:
                    status = json.load(f)
                    return {**default_status, **status}
            except Exception as e:
                logger.error(f"[VoisonaTTS] 读取运行状态失败，使用默认值: {e}")
        return default_status

    def _save_run_status_sync(self):
        status_data = {
            "enable": self.enable,
            "use_pseudo_chinese": self.use_pseudo_chinese,
            "text_reply_mode": self.text_reply_mode,
            "block_text": self.block_text
        }
        try:
            with open(self.status_file, 'w', encoding='utf-8') as f:
                json.dump(status_data, f, ensure_ascii=False)
        except Exception as e:
            logger.error(f"[VoisonaTTS] 保存状态失败: {e}")

    def _load_pronunciation_dict_sync(self):
        if os.path.exists(self.pronunciation_file):
            try:
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    raw_data = json.load(f)
                    self.pronunciation_dict = dict(sorted(raw_data.items(), key=lambda x: len(x[0]), reverse=True))
            except Exception as e:
                logger.error(f"[VoisonaTTS] 加载发音词典失败: {e}")
                
    async def _auto_update_voice_schema_async(self):
        """使用 aiohttp 异步更新声库列表，彻底告别阻塞卡死"""
        if not self.username or not self.password or not self.api_url:
            return
        try:
            base_url = self.api_url.rsplit('/', 1)[0] 
            voices_url = f"{base_url}/voices"
            auth = aiohttp.BasicAuth(self.username, self.password)

            async with aiohttp.ClientSession() as session:
                async with session.get(voices_url, auth=auth, timeout=3) as response:
                    if response.status == 200:
                        data = await response.json()
                        items = data.get("items", [])
                        combined_voices = []
                        for v in items:
                            name = v.get('voice_name')
                            version = v.get('voice_version')
                            if name and version:
                                combined = f"{name} ({version})"
                                if combined not in combined_voices:
                                    combined_voices.append(combined)

                        if not combined_voices:
                            return
                            
                        schema_path = os.path.join(os.path.dirname(__file__), "_conf_schema.json")
                        
                        def update_schema_file():
                            if os.path.exists(schema_path):
                                with open(schema_path, 'r', encoding='utf-8') as f:
                                    schema = json.load(f)
                                if "voice_name" in schema:
                                    current_options = schema["voice_name"].get("options", [])
                                    if current_options != combined_voices:
                                        schema["voice_name"]["options"] = combined_voices
                                        schema["voice_name"]["default"] = combined_voices[0]
                                        with open(schema_path, 'w', encoding='utf-8') as f:
                                            json.dump(schema, f, indent=2, ensure_ascii=False)
                                            f.flush()
                                            os.fsync(f.fileno())
                                        logger.info(f"[VoisonaTTS] 自动更新声库列表成功: {combined_voices}")
                                        
                        # 文件写入抛入线程池，避免阻塞异步循环
                        await asyncio.to_thread(update_schema_file)
        except Exception as e:
            logger.debug(f"[VoisonaTTS] 获取声库列表失败: {e}")

    async def _get_or_calculate_base_params(self) -> dict:
        def get_manual_fallback():
            try:
                return {
                    "voice_alp": float(self.voice_alp),
                    "voice_pitch": float(self.voice_pitch),
                    "voice_huskiness": float(self.voice_huskiness),
                    "voice_intonation": float(self.voice_intonation),
                    "base_speed": float(self.manual_base_speed),
                    "base_weights": [
                        float(self.weight_neutral), float(self.weight_happy),
                        float(self.weight_shy), float(self.weight_angry), float(self.weight_sad)
                    ]
                }
            except Exception as e:
                logger.error(f"[VoisonaTTS] 提取手动配置参数失败: {e}")
                return {"voice_alp": 0.0, "voice_pitch": 0.0, "voice_huskiness": 0.0, "voice_intonation": 1.0, "base_speed": 1.0, "base_weights": [1.0, 0.0, 0.0, 0.0, 0.0]}

        if not self.auto_calculate_voice:
            return get_manual_fallback()

        if not self.persona_desc:
            return {"voice_alp": 0.0, "voice_pitch": 0.0, "voice_huskiness": 0.0, "voice_intonation": 1.0, "base_speed": 1.0, "base_weights": [1.0, 0.0, 0.0, 0.0, 0.0]}
            
        if self.cached_base_params is not None:
            return self.cached_base_params

        logger.info(f"[VoisonaTTS] 首次初始化，正在由 AI 解析物理声线与性格底色: {self.persona_desc}")
        
        prompt = f"""你是一个专业的虚拟歌姬调音师。请根据以下角色人设，推导出对应的物理声线参数和初始情绪底色。
人设：【{self.persona_desc}】

【参数范围要求】（必须严格遵守以下物理极限）：
- voice_alp (声质/年龄感)：-1.00(极度幼态/小孩子) 到 1.00(极度成熟/御姐)，0.00为标准。
- voice_pitch (基础音高)：-600(极度低沉) 到 600(极度尖锐/高音)，0.00为标准。
- voice_huskiness (气声/沙哑)：-10.00(极度清透/实音) 到 10.00(极度沙哑/空灵/虚声)，0.00为标准。一般微调在 -2.00 到 2.00 之间,注意数值偏高会导致声音严重破音和失真！
- voice_intonation (语调起伏)：0.00(毫无起伏/机械/三无) 到 2.00(起伏极度夸张/元气)，1.00为正常标准。
- base_speed (基础语速)：0.65(极慢/迟缓) 到 1.2(极快/急躁)，1.00为标准正常语速。请根据人物性格(如胆小偏慢、活泼偏快)决定。
- base_weights (情绪底色)：5个 0.00 到 1.00 的浮点数，代表[平静, 开心, 害羞, 生气, 悲伤]。

请严格返回以下JSON格式，不要输出任何前言后语和Markdown符号：
{{
  "voice_alp": 0.00,
  "voice_pitch": 0.00,
  "voice_huskiness": 0.00,
  "voice_intonation": 1.00,
  "base_speed": 1.00,
  "base_weights": [0.80, 0.00, 0.00, 0.00, 0.20]
}}"""

        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": {"maxOutputTokens": 200, "temperature": 0.1}}
        base_url = self.trans_api_url.rstrip('/')
        url = f"{base_url}/v1beta/models/{self.trans_model}:generateContent"
        headers = {"x-goog-api-key": self.trans_api_key, "Content-Type": "application/json"}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=payload, timeout=30) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        result_text = data['candidates'][0]['content']['parts'][0]['text'].strip()
                        match = re.search(r'\{.*\}', result_text, re.DOTALL)
                        if match:
                            parsed_params = json.loads(match.group(0), strict=False)
                            if "base_weights" not in parsed_params or len(parsed_params["base_weights"]) != 5:
                                parsed_params["base_weights"] = [1.0, 0.0, 0.0, 0.0, 0.0]
                            if "base_speed" not in parsed_params:
                                parsed_params["base_speed"] = 1.0
                                
                            self.cached_base_params = parsed_params
                            
                            def save_cache():
                                try:
                                    with open(self.cache_file, 'w', encoding='utf-8') as f:
                                        json.dump({"persona_desc": self.persona_desc, "base_params": self.cached_base_params}, f, ensure_ascii=False, indent=2)
                                except Exception as e:
                                    pass
                            
                            await asyncio.to_thread(save_cache)
                                
                            logger.info(f"[VoisonaTTS] AI 声线推演完成并缓存: {self.cached_base_params}")
                            return self.cached_base_params
                    else:
                        logger.error(f"❌ [VoisonaTTS] AI 推演服务响应异常 (HTTP {resp.status})")
        except Exception as e:
            logger.error(f"❌ [VoisonaTTS] AI 推演服务连接失败: {e}")
            
        logger.warning("⚠️ 初始推演失败，已回退至【手动模式】，将使用面板配置参数运行。")
        self.auto_calculate_voice = False 
        return get_manual_fallback()


    @filter.command("vs_on")
    async def tts_on(self, event: AstrMessageEvent):
        self.enable = True
        await asyncio.to_thread(self._save_run_status_sync)
        yield event.plain_result("Voisona 自动语音合成已开启，状态已记录。")

    @filter.command("vs_off")
    async def tts_off(self, event: AstrMessageEvent):
        self.enable = False
        await asyncio.to_thread(self._save_run_status_sync)
        yield event.plain_result("Voisona 自动语音合成已关闭，状态已记录。")

    @filter.command("vs_pseudo")
    async def toggle_pseudo(self, event: AstrMessageEvent):
        self.use_pseudo_chinese = not self.use_pseudo_chinese
        await asyncio.to_thread(self._save_run_status_sync)
        status_str = "开启 (模拟中文读音)" if self.use_pseudo_chinese else "关闭 (标准意译)"
        yield event.plain_result(f"🎙️ 发音模式已切换并保存：{status_str}")

    @filter.command("vs_block")
    async def toggle_block(self, event: AstrMessageEvent):
        """切换是否拦截原始文本回复"""
        self.block_text = not self.block_text
        await asyncio.to_thread(self._save_run_status_sync)
        # 同步更新运行状态（如果有需要的话，也可以加入 run_status.json）
        status_str = "🚫 已开启文本拦截 (仅发送语音)" if self.block_text else "📖 已关闭文本拦截 (显示文本+语音)"
        yield event.plain_result(f"📢 文本显示模式已切换：\n{status_str}")

    @filter.command("vs_msg_mode")
    async def toggle_msg_mode(self, event: AstrMessageEvent):
        if self.text_reply_mode == "LLM 原始回复":
            self.text_reply_mode = "TTS 译文"
        else:
            self.text_reply_mode = "LLM 原始回复"
        await asyncio.to_thread(self._save_run_status_sync)
        yield event.plain_result(f"💬 文本回复模式已切换并保存：{self.text_reply_mode}")    

    @filter.command("vs_status")
    async def tts_status(self, event: AstrMessageEvent):
        status = "🟢 开启" if self.enable else "🔴 关闭"
        pseudo_status = "伪中文 (直接音译)" if self.use_pseudo_chinese else "标准 (日文意译)"
        block_status = "已拦截" if self.block_text else "已放行"
        
        params = await self._get_or_calculate_base_params()
        
        weights = params.get("base_weights", [0,0,0,0,0])
        w_text = f"平:{weights[0]:.2f} | 喜:{weights[1]:.2f} | 羞:{weights[2]:.2f} | 怒:{weights[3]:.2f} | 哀:{weights[4]:.2f}"
        
        detail_text = (
            f"🎙️ Voisona 自动语音状态: 【{status}】\n"
            f"--------------------------\n"
            f"🔧 核心运行配置：\n"
            f"• 当前声线: {self.voice_name}\n"
            f"• 发音模式: {pseudo_status}\n"
            f"• 文本显示: {self.text_reply_mode} (原文拦截: {block_status})\n"
            f"--------------------------\n"
            f"👤 当前生效参数 (可用于手动填写锁定)：\n"
            f"• 参数模式: {'🧠 AI 自动推演' if self.auto_calculate_voice else '⚙️ 手动锁定'}\n"
            f"• 年龄(alp): {params.get('voice_alp'):.2f}\n"
            f"• 音高(pitch): {params.get('voice_pitch'):.2f}\n"
            f"• 气声(husky): {params.get('voice_huskiness'):.2f}\n"
            f"• 起伏(inton): {params.get('voice_intonation'):.2f}\n"
            f"• 基础语速: {params.get('base_speed'):.2f}\n"
            f"🎭 性格底色权重：\n"
            f"  {w_text}\n"
            f"--------------------------\n"
            f"📚 词典条数: {len(self.pronunciation_dict)} 条"
        )
        yield event.plain_result(detail_text)

    @filter.command("vs_update")
    async def update_schema(self, event: AstrMessageEvent):
        await self._auto_update_voice_schema_async()
        yield event.plain_result("声库列表已尝试更新，请刷新 Web 页面或重启插件查看。")

    @filter.command("vs_dict")
    async def add_pronunciation(self, event: AstrMessageEvent, word: str = None, pron: str = None):
        if not word or not pron:
            yield event.plain_result("❌ 格式错误。请使用：/vs_dict <原文> <读音>\n示例：/vs_dict 懒喵 ダラネコ")
            return

        def process_dict():
            data = {}
            if os.path.exists(self.pronunciation_file):
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            data[word] = pron
            with open(self.pronunciation_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self._load_pronunciation_dict_sync()
            
        try:
            await asyncio.to_thread(process_dict)
            logger.info(f"[VoisonaTTS] 用户 {event.get_sender_id()} 添加了词条: {word} -> {pron}")
            yield event.plain_result(f"✅ 词典添加成功！\n原文：{word}\n读音：{pron}\n(已立即生效，无需重启)")
        except Exception as e:
            logger.error(f"[VoisonaTTS] 添加词典失败: {e}")
            yield event.plain_result(f"❌ 添加失败，请检查后台日志。")

    @filter.command("vs_dict_del")
    async def del_pronunciation(self, event: AstrMessageEvent, word: str = None):
        if not word:
            yield event.plain_result("❌ 格式错误。请使用：/vs_dict_del <原文>\n示例：/vs_dict_del ランミャオ")
            return

        def process_del():
            data = {}
            if os.path.exists(self.pronunciation_file):
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            if word in data:
                del data[word]
                with open(self.pronunciation_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                self._load_pronunciation_dict_sync()
                return True
            return False

        try:
            success = await asyncio.to_thread(process_del)
            if success:
                logger.info(f"[VoisonaTTS] 用户 {event.get_sender_id()} 删除了词条: {word}")
                yield event.plain_result(f"✅ 词条删除成功：{word}")
            else:
                yield event.plain_result(f"❓ 词典中未找到词条：{word}")
        except Exception as e:
            logger.error(f"[VoisonaTTS] 删除词典失败: {e}")
            yield event.plain_result(f"❌ 删除失败，请检查后台日志。")

    @filter.command("vs_dict_list")
    async def list_pronunciations(self, event: AstrMessageEvent):
        if not self.pronunciation_dict:
            yield event.plain_result("💡 当前发音词典为空，快使用 /vs_dict 添加一个吧！")
            return

        header = f"📖 当前发音词典 (共 {len(self.pronunciation_dict)} 条)：\n"
        separator = "--------------------------\n"
        items_list = [f"• {word}  →  {pron}" for word, pron in self.pronunciation_dict.items()]
        
        result_text = header + separator + "\n".join(items_list)
        yield event.plain_result(result_text)

    @filter.command("vs_help")
    async def vs_help(self, event: AstrMessageEvent):
        help_text = (
            "🎙️ Voisona TTS 全指令指南\n"
            "--------------------------\n"
            "🔹 【核心状态控制】\n"
            "• /vs_on / /vs_off : 总开关\n"
            "• /vs_pseudo : 切换 伪中文/标准意译 模式\n"
            "• /vs_block : 切换 拦截/放行 原始文本回复 显示\n"
            "• /vs_msg_mode : 切换 原始中文/TTS译文 显示\n"
            "• /vs_status : 查看当前全量运行参数\n\n"
            "🔸 【发音调教与维护】\n"
            "• /vs_dict <原文> <读音> : 添加发音词条\n"
            "• /vs_dict_del <原文> : 删除发音词条\n"
            "• /vs_dict_list : 列出当前所有自定义词典\n"
            "• /vs_update : 强制同步本地 VoiSona 声库列表\n\n"
            "📖 【进阶说明】\n"
            "• 物理参数(ALP/Pitch等)与协议模板请前往 Web 面板修改。\n"
            "--------------------------\n"
            "💡 模式建议：调试发音时开启 /vs_msg_mode 配合 /vs_pseudo 使用。"
        )
        yield event.plain_result(help_text)

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: AstrBotConfig):
        # 增加 is_stopped() 检查，拦截无效请求
        if not self.enable or event.is_stopped():
            return

        voice_rule = self.config.get("voice_protocol_template", "")

        if not voice_rule.strip() or "首行" in voice_rule:
            voice_rule = "\n\n请务必在回复的**最末尾**（而不是开头）附上 JSON 语音协议块：{\"ja\": \"...\", \"emo\": [...], \"speed\": 1.0}"

        use_pseudo = self.use_pseudo_chinese

        if use_pseudo:
            mode_suffix = (
                "\n\n【特殊要求：多语言混合发音模式(最高优先级)】\n"
                "当前处于“伪中文+标准外来语”模式，请在生成 JSON 的 ja 字段时严格执行以下混合转写规则：\n"
                "1. 【针对中文部分】：必须直接按其“中文拼音发音”转写为日文片假名（纯音译，模拟中文发音），绝对严禁意译成日文单词！例如：'你好' -> 'ニーハオ'，'懒喵' -> 'ランミャオ'。\n"
                "2. 【针对英文部分】：必须按“标准的日文外来语（和製英語）”读音转写为片假名，切勿使用中文口音模拟。例如：'Apple' -> 'アップル'，'Hello' -> 'ハロー'，'OK' -> 'オーケー'。\n"
                "3. 将上述两部分自然拼接输出，标点符号使用日文全角标点。"
            )
        else:
            mode_suffix = (
                "\n\n【特殊要求：标准纯日文模式(最高优先级)】\n"
                "当前处于“标准意译”模式。请将所有中文意译为地道、自然的日语表达，英文按标准日文外来语处理。最终在 ja 字段中输出符合日语语法的句子（可包含汉字和平片假名）。"
            )
            
        if not voice_rule.strip():
            voice_rule = "\n\n请在回复首行包含 JSON 语音协议块：{\"ja\": \"...\", \"emo\": [...], \"speed\": 1.0}"

        req.system_prompt = (req.system_prompt or "") + "\n\n" + voice_rule + mode_suffix
        logger.debug(f"[VoisonaTTS] 语音开启，已根据用户配置注入 TTS 协议。伪中文模式: {use_pseudo}")

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        # 增加 is_stopped() 检查
        if not resp.completion_text or event.is_stopped(): 
            return
            
        all_blocks = re.findall(r'\{.*?\}', resp.completion_text, re.DOTALL)
        voice_protocol = None
        display_text = resp.completion_text
        
        for block in all_blocks:
            try:
                data = json.loads(block, strict=False)
                if "ja" in data:
                    voice_protocol = data
                    display_text = display_text.replace(block, "").strip()
                    break 
            except Exception as e:
                # 指定异常捕获类型
                continue
            
        display_text = re.sub(r'\*\*|__', '', display_text)
        display_text = re.sub(r'```json\s*|```', '', display_text)

        if not self.enable:
            resp.completion_text = display_text
            return
                
        if voice_protocol:
            ja_text = voice_protocol.get("ja", "")

            if self.use_pseudo_chinese:
            # 1. 使用正则暴力抹除所有空白字符（包括空格、全角空格、换行符、制表符）
                ja_text = re.sub(r'\s+', '', ja_text)

            for word, pron in self.pronunciation_dict.items():
                ja_text = ja_text.replace(word, pron)
                logger.debug(f"[VoisonaTTS] 触发词条替换: {word} -> {pron}")

            if self.text_reply_mode == "TTS 译文":
                resp.completion_text = ja_text if ja_text else "解析失败"
            else:
                resp.completion_text = display_text

        if not voice_protocol:
            return
        
        # 1. 源头截断：确保 AI 的原始输入在合法范围内
        raw_emo = voice_protocol.get("emo", [1.0, 0, 0, 0, 0])
        # 使用 min(1.0, max(0.0, float(w))) 物理压平
        dynamic_weights = [max(0.0, min(1.0, float(w))) for w in (list(raw_emo) + [0.0] * 5)[:5]]
        
        dynamic_speed = float(voice_protocol.get("speed", 1.0))

        try:
            base_params = await self._get_or_calculate_base_params()
            base_weights = base_params.get("base_weights", [1.0, 0, 0, 0, 0])
            base_speed = base_params.get("base_speed", 1.0)

            final_weights = [round(b * 0.6 + d * 0.4, 3) for b, d in zip(base_weights, dynamic_weights)]
            final_speed = round(base_speed * 0.4 + dynamic_speed * 0.6, 2)

            # 1. 定义情绪标签，确保顺序与 base_weights 一致：[平, 喜, 羞, 怒, 哀]
            emo_labels = ["平", "喜", "羞", "怒", "哀"]
            # 2. 格式化情绪字符串，展示最终生效的融合权重
            emo_detail = " ".join([f"{label}:{weight:.2f}" for label, weight in zip(emo_labels, final_weights)])

            logger.info(f"[VoisonaTTS] 🧠 实时调音参数 -> 情绪: [{emo_detail}] | 最终语速: {final_speed}")
            logger.debug(f"[VoisonaTTS] 🚀 正在发送至 Voisona 的文本内容: {ja_text}")
            logger.info(f"[VoisonaTTS] 📥 AI 原始 emo 序列: {dynamic_weights} | 语速: {dynamic_speed}")

            file_path = await self.speak_async(ja_text, final_speed, final_weights, base_params)
            
            if file_path:
                logger.info(f"[VoisonaTTS] 语音生成完毕，正在发送...")
                await event.send(event.chain_result([Comp.Record(file=file_path)]))
                
                if self.block_text:
                    event.stop_event()

                async def delayed_remove(path):
                    await asyncio.sleep(30)
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except Exception as e:
                        logger.error(f"[VoisonaTTS] 清理语音文件失败: {e}")
                
                # 为清除任务创建引用，防止中途被回收
                task = asyncio.create_task(delayed_remove(file_path))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            else:
                logger.warning("[VoisonaTTS] 语音合成返回为空，跳过发送。")

        except Exception as e:
            logger.error(f"[VoisonaTTS] 语音处理链条异常: {e}")

    async def speak_async(self, content: str, speed: float, final_weights: list, base_params: dict):
        file_name = f"voice_{datetime.now().strftime('%Y%m%d_%H%M%S')}.wav"
        file_path = os.path.abspath(os.path.join(self.temp_dir, file_name))
        
        actual_name = "leur_ja_JP" 
        actual_version = "2.0.4"   
        if self.voice_name:
            match = re.match(r"^(.*?)\s*[（\(](.*?)[）\)]$", self.voice_name)
            if match:
                actual_name = match.group(1).strip()
                actual_version = match.group(2).strip()
            else:
                actual_name = self.voice_name.strip()
        
        payload = {
            "force_enqueue": True,
            "destination": "file",
            "output_file_path": file_path,
            "language": "ja_JP",
            "voice_name": actual_name,    
            "voice_version": actual_version,
            "text": content,
            "global_parameters": {
                "alp": max(-1.00, min(1.00, float(base_params.get("voice_alp", 0.00)))),
                "huskiness": max(-10.00, min(10.00, float(base_params.get("voice_huskiness", 0.00)))),
                "intonation": max(0.00, min(2.00, float(base_params.get("voice_intonation", 1.00)))),
                "pitch": max(-600, min(600, float(base_params.get("voice_pitch", 0.00)))),
                "speed": max(0.20, min(5.00, float(speed))), 
                "style_weights": [max(0.00, min(1.00, float(w))) for w in final_weights], 
                "volume": 0
            }
        }

        auth = aiohttp.BasicAuth(self.username, self.password)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(self.api_url, auth=auth, json=payload, timeout=10) as response:
                    if response.status != 201:
                        return None
                    res_json = await response.json()
                    job_uuid = res_json.get("uuid")

                await asyncio.sleep(0.5)
                
                check_url = f"{self.api_url}/{job_uuid}"
                last_status = None
                
                for i in range(250):
                    try:
                        async with session.get(check_url, auth=auth, timeout=5) as status_res:
                            if status_res.status == 200:
                                status_data = await status_res.json()
                                current_status = status_data.get("status")
                                
                                if current_status != last_status:
                                    logger.info(f"[VoisonaTTS] 任务进度更新: {current_status}")
                                    last_status = current_status
                                
                                state = status_data.get("state")
                                if state == "succeeded":
                                    return file_path
                                if state == "failed":
                                    logger.error(f"[VoisonaTTS] 任务失败，UUID: {job_uuid}")
                                    return None
                    except Exception as poll_e:
                        logger.debug(f"[VoisonaTTS] 轮询期间网络波动: {poll_e}")
                    
                    await asyncio.sleep(0.2)
                
                logger.warning(f"[VoisonaTTS] 任务超时未完成: {job_uuid}")
                return None

        except Exception as e:
            logger.error(f"[VoisonaTTS] API 调用异常: {e}")
            return None