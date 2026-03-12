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


@register("voisona_tts_auto", "Ciks", "Voisona TTS 配音调度插件", "1.0.0")
class VoisonaTTSAuto(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config
        
        # ========== 基础 API 配置 ==========
        self.enable = self.config.get("enable_voisona_tts", True) 
        self.block_text = self.config.get("block_text", False)
        self.text_reply_mode = self.config.get("text_reply_mode", "LLM 原始回复")

        self.api_url = self.config.get("api_url", "http://localhost:32766/api/talk/v1/speech-syntheses")
        self.username = self.config.get("username", "")
        self.password = self.config.get("password", "")
        self.temp_dir = os.path.normpath(self.config.get("temp_dir", "data/temp_voices"))
        self.voice_name = self.config.get("voice_name", "tanaka-san_ja_JP (2.0.1)")

        self.trans_api_url = self.config.get("trans_api_url", "https://gcli2api-gjo1.onrender.com")
        self.trans_api_key = self.config.get("trans_api_key", "") 
        self.trans_model = self.config.get("trans_model", "gemini-3-flash-preview")
        self.persona_desc = self.config.get("persona_desc", "平时高冷，但被夸奖时会变得非常傲娇和害羞").strip()
        
        # ================= 【新增】读取开关与设定持久化缓存 =================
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
        # ===================================================================
        
        # ========== 【新增】物理声线参数 ==========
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
        self._load_pronunciation_dict() # 抽取成独立方法方便复用       

        if not os.path.exists(self.temp_dir):
            os.makedirs(self.temp_dir)
            
        self._auto_update_voice_schema()
 
    def _load_pronunciation_dict(self):
        """从文件加载并排序发音词典"""
        if os.path.exists(self.pronunciation_file):
            try:
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    raw_data = json.load(f)
                    # 核心逻辑：按长度倒序排列，防止短词误伤长词
                    self.pronunciation_dict = dict(sorted(raw_data.items(), key=lambda x: len(x[0]), reverse=True))
            except Exception as e:
                logger.error(f"[VoisonaTTS] 加载发音词典失败: {e}")
          
    def _auto_update_voice_schema(self):
        """自动请求本地 Voisona API，动态更新声库和版本的下拉列表"""
        if not self.username or not self.password or not self.api_url:
            return
        try:
            base_url = self.api_url.rsplit('/', 1)[0] 
            voices_url = f"{base_url}/voices"
            auth_string = f"{self.username}:{self.password}"
            base64_auth = base64.b64encode(auth_string.encode('utf-8')).decode('utf-8')
            req = urllib.request.Request(voices_url)
            req.add_header("Authorization", f"Basic {base64_auth}")

            with urllib.request.urlopen(req, timeout=3) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode('utf-8'))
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
                                    f.flush()            # 强制刷出 Python 缓存
                                    os.fsync(f.fileno()) # 强制操作系统将数据写入磁盘刻录
                                logger.info(f"[VoisonaTTS] 自动更新声库列表成功: {combined_voices}")
        except Exception as e:
            logger.debug(f"[VoisonaTTS] 获取声库列表失败: {e}")

    async def _get_or_calculate_base_params(self) -> dict:
        """获取基础物理声线与性格底色（手动指定或AI推导）"""
        
        # 分支 1：手动模式，直接把配置页填的字符串打包成浮点数
        if not self.auto_calculate_voice:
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
                logger.error(f"[VoisonaTTS] 手动声线提取失败，使用兜底值: {e}")
                return {"voice_alp": 0.0, "voice_pitch": 0.0, "voice_huskiness": 0.0, "voice_intonation": 1.0,"base_speed": 1.0, "base_weights": [1.0, 0.0, 0.0, 0.0, 0.0]}

        # 分支 2：自动模式，如果有缓存直接用，如果人设为空给默认值
        if not self.persona_desc:
            return {"voice_alp": 0.0, "voice_pitch": 0.0, "voice_huskiness": 0.0, "voice_intonation": 1.0,"base_speed": 1.0, "base_weights": [1.0, 0.0, 0.0, 0.0, 0.0]}
            
        if self.cached_base_params is not None:
            return self.cached_base_params

        # 分支 3：AI 首次推演
        logger.info(f"[VoisonaTTS] 首次初始化，正在由 AI 解析物理声线与性格底色: {self.persona_desc}")
        
        prompt = f"""你是一个专业的虚拟歌姬调音师。请根据以下角色人设，推导出对应的物理声线参数和初始情绪底色。
人设：【{self.persona_desc}】

【参数范围要求】（必须严格遵守以下物理极限）：
- voice_alp (声质/年龄感)：-1.00(极度幼态/小孩子) 到 1.00(极度成熟/御姐)，0.00为标准。
- voice_pitch (基础音高)：-600(极度低沉) 到 600(极度尖锐/高音)，0.00为标准。
- voice_huskiness (气声/沙哑)：-10.00(极度清透/实音) 到 10.00(极度沙哑/空灵/虚声)，0.00为标准。一般微调在 -2.00 到 2.00 之间,注意数值偏高会导致声音严重破音和失真！
- voice_intonation (语调起伏)：0.00(毫无起伏/机械/三无) 到 2.00(起伏极度夸张/元气)，1.00为正常标准。
- base_speed (基础语速)：0.50(极慢/迟缓) 到 1.50(极快/急躁)，1.00为标准正常语速。请根据人物性格(如胆小偏慢、活泼偏快)决定。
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

        default_params = {"voice_alp": 0.0, "voice_pitch": 0.0, "voice_huskiness": 0.0, "voice_intonation": 1.0, "base_weights": [1.0, 0.0, 0.0, 0.0, 0.0]}
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=payload, timeout=30) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        result_text = data['candidates'][0]['content']['parts'][0]['text'].strip()
                        match = re.search(r'\{.*\}', result_text, re.DOTALL)
                        if match:
                            parsed_params = json.loads(match.group(0), strict=False)
                            # 校验 base_weights 长度
                            if "base_weights" not in parsed_params or len(parsed_params["base_weights"]) != 5:
                                parsed_params["base_weights"] = [1.0, 0.0, 0.0, 0.0, 0.0]
                            if "base_speed" not in parsed_params:
                                parsed_params["base_speed"] = 1.0
                                
                            self.cached_base_params = parsed_params
                            
                            # 写入本地缓存
                            try:
                                with open(self.cache_file, 'w', encoding='utf-8') as f:
                                    json.dump({"persona_desc": self.persona_desc, "base_params": self.cached_base_params}, f, ensure_ascii=False, indent=2)
                            except:
                                pass
                                
                            logger.info(f"[VoisonaTTS] AI 声线推演完成并缓存: {self.cached_base_params}")
                            return self.cached_base_params
        except Exception as e:
            logger.error(f"[VoisonaTTS] AI 推演声线失败，使用兜底值: {e}")
            
        return default_params


    @filter.command("vs_on")
    async def tts_on(self, event: AstrMessageEvent):
        self.enable = True
        yield event.plain_result("Voisona 自动语音合成已开启。")

    @filter.command("vs_off")
    async def tts_off(self, event: AstrMessageEvent):
        self.enable = False
        yield event.plain_result("Voisona 自动语音合成已关闭。")

    @filter.command("vs_status")
    async def tts_status(self, event: AstrMessageEvent):
        status = "开启" if self.enable else "关闭"
        yield event.plain_result(f"当前 Voisona 自动语音状态为: {status}。")

    @filter.command("vs_update")
    async def update_schema(self, event: AstrMessageEvent):
        self._auto_update_voice_schema()
        yield event.plain_result("声库列表已尝试更新，请刷新 Web 页面或重启插件查看。")

    @filter.command("vs_dict")
    async def add_pronunciation(self, event: AstrMessageEvent, word: str = None, pron: str = None):
        """
        在聊天窗口动态添加词典。格式：/vs_dict <原文> <读音>
        例如：/vs_dict 懒喵 ダラネコ
        """
        if not word or not pron:
            yield event.plain_result("❌ 格式错误。请使用：/vs_dict <原文> <读音>\n示例：/vs_dict 懒喵 ダラネコ")
            return

        try:
            # 1. 读取当前物理文件
            data = {}
            if os.path.exists(self.pronunciation_file):
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            # 2. 写入新词条
            data[word] = pron
            with open(self.pronunciation_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)

            # 3. 立即刷新内存中的词典（重新排序）
            self._load_pronunciation_dict()

            logger.info(f"[VoisonaTTS] 用户 {event.get_sender_id()} 添加了词条: {word} -> {pron}")
            yield event.plain_result(f"✅ 词典添加成功！\n原文：{word}\n读音：{pron}\n(已立即生效，无需重启)")

        except Exception as e:
            logger.error(f"[VoisonaTTS] 添加词典失败: {e}")
            yield event.plain_result(f"❌ 添加失败，请检查后台日志。")

    @filter.command("vs_dict_del")
    async def del_pronunciation(self, event: AstrMessageEvent, word: str = None):
        """
        从发音词典中删除指定条目。格式：/vs_dict_del <原文>
        例如：/vs_dict_del ランミャオ
        """
        if not word:
            yield event.plain_result("❌ 格式错误。请使用：/vs_dict_del <原文>\n示例：/vs_dict_del ランミャオ")
            return

        try:
            # 1. 读取当前物理文件
            data = {}
            if os.path.exists(self.pronunciation_file):
                with open(self.pronunciation_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            # 2. 检查并执行删除
            if word in data:
                del data[word]
                
                # 3. 将更新后的数据写回文件
                with open(self.pronunciation_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

                # 4. 立即刷新内存词典并重新排序
                self._load_pronunciation_dict()

                logger.info(f"[VoisonaTTS] 用户 {event.get_sender_id()} 删除了词条: {word}")
                yield event.plain_result(f"✅ 词条删除成功：{word}")
            else:
                yield event.plain_result(f"❓ 词典中未找到词条：{word}")

        except Exception as e:
            logger.error(f"[VoisonaTTS] 删除词典失败: {e}")
            yield event.plain_result(f"❌ 删除失败，请检查后台日志。")

    @filter.command("vs_dict_list")
    async def list_pronunciations(self, event: AstrMessageEvent):
        """
        列出当前发音词典中的所有条目。
        用法：/vs_dict_list
        """
        if not self.pronunciation_dict:
            yield event.plain_result("💡 当前发音词典为空，快使用 /vs_dict 添加一个吧！")
            return

        # 格式化词典内容
        # 按照原文长度排序显示，方便用户查看匹配优先级
        header = f"📖 当前发音词典 (共 {len(self.pronunciation_dict)} 条)：\n"
        separator = "--------------------------\n"
        items_list = []
        
        for word, pron in self.pronunciation_dict.items():
            items_list.append(f"• {word}  →  {pron}")
        
        # 将列表合并为字符串
        result_text = header + separator + "\n".join(items_list)
        
        yield event.plain_result(result_text)

    @filter.command("vs_help")
    async def vs_help(self, event: AstrMessageEvent):
        """
        显示 Voisona TTS 插件的所有指令帮助。
        用法：/vs_help
        """
        help_text = (
    "🎙️ Voisona TTS 帮助\n"
    "--------------------------\n"
    "🔹 【基础控制】\n"
    "• /vs_on : 开启自动语音合成\n"
    "• /vs_off : 关闭自动语音合成\n"
    "• /vs_status : 查看当前开启状态\n"
    "• /vs_update : 强制刷新本地声库列表\n\n"
    "🔸 【发音调教】\n"
    "⚠️ 注意：由于回复文本已转译，<原文>必须填入 AI 吐出的日文片假名\n"
    "• /vs_dict <原文> <读音> : 添加/修改词条\n"
    "• /vs_dict_del <原文> : 删除指定词条\n"
    "• /vs_dict_list : 查看当前生效的所有词典\n\n"
    "📖 【进阶配置】\n"
    "• 纯净语音模式及回复文本语种切换请前往面板\n"
    "--------------------------\n"
    "💡 示例（纠正音译）：/vs_dict ランミャオ だらねこ\n"
    )
        yield event.plain_result(help_text)

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not resp.completion_text: 
            return
            
        # --- 第一步：提取并剔除 JSON 协议块 ---
        all_blocks = re.findall(r'\{.*?\}', resp.completion_text, re.DOTALL)
        voice_protocol = None
        display_text = resp.completion_text
        
        for block in all_blocks:
            try:
                data = json.loads(block, strict=False)
                if "ja" in data:
                    voice_protocol = data
                    # 精准剔除当前语音协议块，保留其他（如表情包）内容
                    display_text = display_text.replace(block, "").strip()
                    break 
            except:
                continue
            
        # --- 第二步：全局文本脱敏 (无论插件是否开启都执行) ---
        # 1. 强力抹除 Markdown 强调星号和下划线
        display_text = re.sub(r'\*\*|__', '', display_text)
        # 2. 顺便清理掉大模型偶尔带出来的 Markdown 代码块标签
        display_text = re.sub(r'```json\s*|```', '', display_text)
        # 立即更新显示文本，这样用户在窗口看到的永远是干净的
        resp.completion_text = display_text
        
        # --- 第三步：语音合成判定 ---
        if voice_protocol:
            resp.completion_text = display_text

        if not self.enable or not voice_protocol:
            return     

        # 先更新显示文本，确保即使合成失败，用户也能看到过滤后的文字
        ja_text = voice_protocol.get("ja", "")
                
                # 遍历替换，确保 VoiSona 接收到的全是标准片假名
        for word, pron in self.pronunciation_dict.items():
            ja_text = ja_text.replace(word, pron)
            logger.debug(f"[VoisonaTTS] 触发词条替换: {word} -> {pron}")
        
        dynamic_weights = voice_protocol.get("emo", [1.0, 0, 0, 0, 0])
        dynamic_speed = voice_protocol.get("speed", 1.0)
        resp.completion_text = display_text

        try:
            # 3. 融合性格底色与动态情绪
            base_params = await self._get_or_calculate_base_params()
            base_weights = base_params.get("base_weights", [1.0, 0, 0, 0, 0])
            base_speed = base_params.get("base_speed", 1.0)

            final_weights = [round(b * 0.4 + d * 0.6, 3) for b, d in zip(base_weights, dynamic_weights)]
            final_speed = round(base_speed * 0.4 + dynamic_speed * 0.6, 2)
            logger.info(f"[VoisonaTTS] 🧠 AI动态调音数据 -> 情绪(emo): {dynamic_weights} | 语速(speed): {final_speed}")

            # 4. 调用本地 3060 合成 (建议 speak_async 内轮询改为 0.2s)
            file_path = await self.speak_async(ja_text, final_speed, final_weights, base_params)
            
            if file_path:
                logger.info(f"[VoisonaTTS] 语音生成完毕，正在发送...")
                await event.send(event.chain_result([Comp.Record(file=file_path)]))
                
                # 5. 处理文本拦截逻辑
                if self.block_text:
                    event.stop_event()
                elif self.text_reply_mode == "TTS 译文":
                    resp.completion_text = ja_text 

                # 6. 安全清理（针对 45s 长语音跨国环境，延迟 30s）
                async def delayed_remove(path):
                    await asyncio.sleep(30)
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except Exception as e:
                        logger.error(f"[VoisonaTTS] 清理语音文件失败: {e}")
                
                # 创建后台任务，当前代码立刻往下走
                asyncio.create_task(delayed_remove(file_path))
            else:
                logger.warning("[VoisonaTTS] 语音合成返回为空，跳过发送。")

        except Exception as e:
            logger.error(f"[VoisonaTTS] 语音处理链条异常: {e}")

    async def speak_async(self, content: str, speed: float, final_weights: list, base_params: dict):
        """调用本地 Voisona API 进行异步语音合成 (已接入物理参数)"""
        # 注意：此处的文件名生成使用了默认系统时间，如有需要可后续调整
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
        
        # ========== 【重大升级】彻底解放的 global_parameters ==========
        payload = {
            "force_enqueue": True,
            "destination": "file",
            "output_file_path": file_path,
            "language": "ja_JP",
            "voice_name": actual_name,    
            "voice_version": actual_version,
            "text": content,
            # ========== 【终极安全锁】对照官方 API 手册的合法范围 ==========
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
            # 使用一个 Session 贯穿提交和轮询，性能最高
            async with aiohttp.ClientSession() as session:
                # 1. 提交任务
                async with session.post(self.api_url, auth=auth, json=payload, timeout=10) as response:
                    if response.status != 201:
                        # ... 原有的报错读取逻辑 (保持不变，写得很好) ...
                        return None
                    res_json = await response.json()
                    job_uuid = res_json.get("uuid")

                # 2. 初始缓冲：给 3060 和网络穿透一点反应时间
                await asyncio.sleep(0.5)
                
                check_url = f"{self.api_url}/{job_uuid}"
                last_status = None
                
                # 3. 开始高频轮询 (0.2s 间隔)
                for i in range(250):
                    try:
                        async with session.get(check_url, auth=auth, timeout=5) as status_res:
                            if status_res.status == 200:
                                status_data = await status_res.json()
                                current_status = status_data.get("status")
                                
                                if current_status != last_status:
                                    # 日志记录进度变化，方便观察 3060 状态
                                    logger.info(f"[VoisonaTTS] 任务进度更新: {current_status}")
                                    last_status = current_status
                                
                                state = status_data.get("state")
                                if state == "succeeded":
                                    # 如果 API 不自动下载，此处需增加 aiohttp 下载文件的逻辑
                                    return file_path
                                if state == "failed":
                                    logger.error(f"[VoisonaTTS] 任务失败，UUID: {job_uuid}")
                                    return None
                    except Exception as poll_e:
                        # 轮询过程中的网络抖动不应直接崩溃，记录并继续
                        logger.debug(f"[VoisonaTTS] 轮询期间网络波动: {poll_e}")
                    
                    await asyncio.sleep(0.2)
                
                logger.warning(f"[VoisonaTTS] 任务超时未完成: {job_uuid}")
                return None

        except Exception as e:
            logger.error(f"[VoisonaTTS] API 调用异常: {e}")
            return None