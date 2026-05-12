#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minecraft Mod 全方位翻译工具 (最终版 · 集成位置记录与自动版本适配)
====================================================================
功能：
  · 解压 JAR，翻译 en_us.json → 目标语言
  · 识别加载器 (Fabric / Forge / NeoForge) 并取出元数据中的硬编码
  · 反编译 .class (需 Java) 或 自动回退常量池直接提取
  · 从 Java 源码提取字符串并记录其类名、方法名、行号 → string_locations.json
  · 调用 DeepSeek 大模型批量智能翻译
  · 生成资源包补丁 (pack_format 根据 MC 版本自动设置)
  · 可选的安全硬编码替换 + 重打包 JAR (仅白名单文件，避免黑屏)
  · GUI (tkinter) + 命令行模式

使用前安装依赖：pip install requests
命令行示例：
  python mc_mod_translator_final.py --no-gui --jar mod.jar --api-key sk-xxx --target-lang zh_cn --mc-version 1.21.8
"""

import os, sys, json, re, zipfile, shutil, tempfile, subprocess, time, hashlib
import struct, threading, traceback, argparse
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Set, Optional, Any
from urllib.request import urlretrieve
from fnmatch import fnmatch

import requests

# ===================== 配置 =====================
CFR_VERSION = "0.152"
CFR_URL_OFFICIAL = f"https://repo1.maven.org/maven2/org/benf/cfr/{CFR_VERSION}/cfr-{CFR_VERSION}.jar"
CFR_URL_ALIYUN = f"https://maven.aliyun.com/repository/public/org/benf/cfr/{CFR_VERSION}/cfr-{CFR_VERSION}.jar"
CFR_URL = CFR_URL_ALIYUN

DEEPSEEK_API_BASE = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"          # 官方模型名，若用其他中转请自行修改
DEFAULT_TARGET_LANG = "zh_cn"
BATCH_SIZE = 60

# 扫描文本文件的扩展名
TEXT_EXTENSIONS = {
    ".json", ".lang", ".cfg", ".txt", ".toml", ".yml", ".yaml",
    ".properties", ".ini", ".hjson", ".json5", ".mcmeta",
    ".zs", ".js", ".ts", ".py", ".lua", ".groovy", ".kt", ".xml"
}

# 加载器标识文件
LOADER_DETECTORS = {
    "Fabric": "fabric.mod.json",
    "Forge": "META-INF/mods.toml",
    "NeoForge": "META-INF/neoforge.mods.toml"
}

# pack_format 映射表 (根据 MC 版本)
PACK_FORMAT_MAP = {
    "1.20.1": 15, "1.20.2": 18, "1.20.3": 18, "1.20.4": 18,
    "1.20.5": 24, "1.20.6": 24,
    "1.21": 34, "1.21.1": 34,
    "1.21.2": 42, "1.21.3": 42,
    "1.21.4": 45,
    "1.21.5": 46,
    "1.21.8": 64   # 用户指定
}
DEFAULT_MC_VERSION = "1.21.8"

# 硬编码替换的安全白名单 (glob 模式)
SAFE_REPLACE_PATTERNS = [
    "assets/*/lang/*.json",
    "data/*/patchouli_books/**/*.json",
    "data/*/quests/**/*.json",
    "config/*.cfg"
]
SAFE_REPLACE_BLACKLIST = [
    "META-INF/mods.toml",
    "META-INF/neoforge.mods.toml",
    "fabric.mod.json",
    "pack.mcmeta"
]

# ===================== 工具函数 =====================
def is_natural_language(s: str) -> bool:
    if not s or len(s) < 2:
        return False
    if re.fullmatch(r'[\d\s\W_]+', s):
        return False
    if re.fullmatch(r'[a-z_]+:[a-z_/\.]+', s):
        return False
    if re.fullmatch(r'[A-Z_][A-Z_\d]*', s):
        return False
    if re.fullmatch(r'[a-z]+([A-Z][a-z\d]*)+', s):
        return False
    if re.search(r'[a-zA-Z]{2,}', s):
        if ' ' in s or len(s) > 10:
            return True
    return False

def matches_any_pattern(path: str, patterns: List[str]) -> bool:
    return any(fnmatch(path, p) for p in patterns)

# ===================== 翻译器 =====================
class DeepSeekTranslator:
    def __init__(self, api_key, api_base=DEEPSEEK_API_BASE, model=DEEPSEEK_MODEL):
        self.api_base = api_base.rstrip('/')
        self.api_key = api_key
        self.model = model
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        })

    def translate_batch(self, texts, source_lang="英语", target_lang="简体中文") -> Dict[str, str]:
        if not texts:
            return {}
        unique = list(dict.fromkeys(texts))
        numbered = {f"<{i}>": t for i, t in enumerate(unique)}
        system = (
            "你是一个严格的游戏本地化翻译器，只输出 JSON 对象，不要解释。\n"
            f"将文本从{source_lang}翻译为{target_lang}，保留格式化代码和占位符。非自然语言保留原样。"
        )
        user = f"待翻译：{json.dumps(numbered, ensure_ascii=False)}\n返回 JSON："
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user}
            ],
            "temperature": 0.1,
            "max_tokens": 4096
        }
        for _ in range(3):
            try:
                r = self.session.post(f"{self.api_base}/chat/completions", json=payload, timeout=120)
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"].strip()
                content = re.sub(r'^```(?:json)?\s*', '', content).rstrip('`').strip()
                result = json.loads(content)
                return {unique[i]: result.get(f"<{i}>", unique[i]) for i in range(len(unique))}
            except Exception:
                time.sleep(2)
        return {t: t for t in texts}

    def translate_in_chunks(self, texts, batch_size=BATCH_SIZE, callback=None):
        all_trans = {}
        total = len(texts)
        for i in range(0, total, batch_size):
            batch = texts[i:i+batch_size]
            if callback: callback(min(i+batch_size, total), total)
            all_trans.update(self.translate_batch(batch))
        return all_trans

# ===================== 字符串提取工具 =====================
def extract_strings_from_text(content: str) -> List[str]:
    strings = []
    for match in re.finditer(r'"((?:[^"\\]|\\.)*)"', content):
        raw = match.group(1).replace('\\"','"').replace('\\n','\n').replace('\\t','\t').replace('\\\\','\\')
        if raw.strip() and is_natural_language(raw):
            strings.append(raw)
    return strings

def extract_strings_from_file(file_path: Path) -> List[str]:
    for enc in ['utf-8', 'gbk', 'latin-1', 'cp1252']:
        try:
            return extract_strings_from_text(file_path.read_text(encoding=enc))
        except:
            continue
    return []

# ---------- 直接读取 .class 常量池 ----------
def extract_strings_from_class_file(file_path: Path) -> List[str]:
    strings = []
    try:
        data = file_path.read_bytes()
        if len(data) < 8 or struct.unpack('>I', data[:4])[0] != 0xCAFEBABE:
            return []
        cp_count = struct.unpack('>H', data[8:10])[0] - 1
        offset = 10
        i = 0
        while i < cp_count and offset < len(data):
            tag = data[offset]
            offset += 1
            if tag == 1:  # CONSTANT_Utf8
                length = struct.unpack('>H', data[offset:offset+2])[0]
                offset += 2
                if offset + length <= len(data):
                    raw = data[offset:offset+length].decode('utf-8', errors='replace')
                    offset += length
                    if raw.strip() and is_natural_language(raw):
                        strings.append(raw)
            elif tag in (3,4): offset += 4
            elif tag in (5,6): offset += 8; i += 1
            elif tag == 7: offset += 2
            elif tag == 8: offset += 2
            elif tag in (9,10,11): offset += 4
            elif tag == 12: offset += 4
            elif tag == 15: offset += 3
            elif tag == 16: offset += 2
            elif tag == 17: offset += 4
            elif tag == 18: offset += 4
            elif tag == 19: offset += 2
            elif tag == 20: offset += 2
            else: break
            i += 1
    except:
        pass
    return strings

# ===================== 加载器检测 =====================
def detect_loader(extract_dir: Path) -> str:
    for loader, rel in LOADER_DETECTORS.items():
        if (extract_dir / rel).exists():
            return loader
    return "Unknown"

def extract_metadata_strings(extract_dir: Path, loader: str) -> List[str]:
    strings = []
    if loader == "Fabric":
        fabric_json = extract_dir / "fabric.mod.json"
        if fabric_json.exists():
            try:
                data = json.loads(fabric_json.read_text(encoding='utf-8'))
                def _extract(obj):
                    if isinstance(obj, str) and is_natural_language(obj):
                        strings.append(obj)
                    elif isinstance(obj, dict):
                        for v in obj.values(): _extract(v)
                    elif isinstance(obj, list):
                        for item in obj: _extract(item)
                _extract(data)
            except: pass
    elif loader in ("Forge", "NeoForge"):
        toml_path = extract_dir / LOADER_DETECTORS[loader]
        if toml_path.exists():
            try:
                content = toml_path.read_text(encoding='utf-8')
                for m in re.finditer(r'=\s*"((?:[^"\\]|\\.)*)"', content):
                    raw = m.group(1).replace('\\"','"').replace('\\n','\n').replace('\\t','\t')
                    if raw.strip() and is_natural_language(raw):
                        strings.append(raw)
            except: pass
    return strings

# ===================== Mod 翻译引擎 =====================
class ModTranslator:
    def __init__(self, jar_path, output_dir, log_callback=None, java_path=None, mc_version=None):
        self.jar_path = Path(jar_path).resolve()
        self.jar_name = self.jar_path.stem
        self.temp_dir = Path(tempfile.mkdtemp(prefix="mc_mod_"))
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.extract_dir = self.temp_dir / "extracted"
        self.extract_dir.mkdir()
        self.log = log_callback or print
        self.translator = None

        self.log(f"解压: {self.jar_path.name}")
        with zipfile.ZipFile(self.jar_path) as zf:
            zf.extractall(self.extract_dir)

        self.loader = detect_loader(self.extract_dir)
        self.log(f"加载器: {self.loader}")

        self.java_cmd = java_path or self._find_java()

        # MC 版本
        self.mc_version = mc_version or self._guess_mc_version()
        self.pack_format = self._get_pack_format()
        self.log(f"Minecraft 版本: {self.mc_version} (pack_format: {self.pack_format})")

    def set_translator(self, translator):
        self.translator = translator

    @staticmethod
    def find_java() -> Optional[str]:
        java_home = os.environ.get("JAVA_HOME")
        if java_home:
            p = Path(java_home) / "bin" / "java.exe"
            if p.exists(): return str(p)
        try:
            subprocess.run(["java", "-version"], capture_output=True, check=True, timeout=10)
            return "java"
        except:
            return None

    @staticmethod
    def _find_java():
        return ModTranslator.find_java()

    def _guess_mc_version(self):
        # 尝试从 fabric.mod.json / mods.toml 读取
        try:
            fabric = json.loads((self.extract_dir / "fabric.mod.json").read_text())
            deps = fabric.get("depends", {})
            if "minecraft" in deps:
                m = re.search(r'(\d+\.\d+(?:\.\d+)?)', deps["minecraft"])
                if m: return m.group(1)
        except: pass
        try:
            toml = (self.extract_dir / LOADER_DETECTORS.get(self.loader, "")).read_text()
            m = re.search(r'loaderVersion\s*=\s*"\[(\d+\.\d+(?:\.\d+)?),\)"', toml)
            if m: return m.group(1)
        except: pass
        return DEFAULT_MC_VERSION

    def _get_pack_format(self):
        if self.mc_version in PACK_FORMAT_MAP:
            return PACK_FORMAT_MAP[self.mc_version]
        prefix = ".".join(self.mc_version.split(".")[:2])
        for ver, fmt in PACK_FORMAT_MAP.items():
            if ver.startswith(prefix):
                return fmt
        return PACK_FORMAT_MAP.get(DEFAULT_MC_VERSION, 34)

    # ---- 语言文件翻译 ----
    def find_lang_files(self) -> List[Path]:
        lang_files = []
        for root, dirs, files in os.walk(self.extract_dir):
            if "lang" in dirs:
                en = Path(root) / "lang" / "en_us.json"
                if en.exists(): lang_files.append(en)
        return lang_files

    def translate_lang_files(self, target_lang: str) -> int:
        if not self.translator: raise RuntimeError("翻译器未设置")
        total = 0
        for en_file in self.find_lang_files():
            self.log(f"  语言文件: {en_file.relative_to(self.extract_dir)}")
            data = json.loads(en_file.read_text(encoding='utf-8'))
            entries = {k:v for k,v in data.items() if isinstance(v,str) and v.strip()}
            if not entries: continue
            texts = list(entries.values())
            trans = self.translator.translate_in_chunks(texts)
            translated = sum(1 for t in texts if trans.get(t, t) != t)
            self.log(f"    实际翻译: {translated} / {len(texts)}")
            if translated == 0:
                self.log("    ⚠ 没有条目被翻译，请检查 API 模型名和网络！", "warning")
            new_data = {k: trans.get(v, v) if isinstance(v,str) else v for k,v in data.items()}
            target_file = en_file.parent / f"{target_lang}.json"
            target_file.write_text(json.dumps(new_data, ensure_ascii=False, indent=2), encoding='utf-8')
            total += len(texts)
        return total

    # ---- CFR 反编译 ----
    def _download_cfr(self) -> Path:
        base_dir = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
        local_jar = base_dir / f"cfr-{CFR_VERSION}.jar"
        if local_jar.exists():
            self.log("使用本地 CFR")
            return local_jar
        cfr_jar = self.temp_dir / f"cfr-{CFR_VERSION}.jar"
        if cfr_jar.exists(): return cfr_jar
        self.log("下载 CFR...")
        try: urlretrieve(CFR_URL, cfr_jar)
        except: urlretrieve(CFR_URL_OFFICIAL, cfr_jar)
        return cfr_jar

    def decompile(self) -> Optional[Path]:
        if not self.java_cmd:
            self.log("未找到 Java，无法反编译")
            return None
        src_dir = self.temp_dir / "decompiled_src"
        src_dir.mkdir(exist_ok=True)
        cfr_jar = self._download_cfr()
        self.log("反编译 .class ...")
        cmd = [self.java_cmd, "-jar", str(cfr_jar), str(self.extract_dir),
               "--outputdir", str(src_dir), "--caseinsensitivefs", "true", "--silent", "true"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=600,
                           encoding='utf-8', errors='replace')
        except subprocess.TimeoutExpired:
            self.log("⚠ 反编译超时")
        java_files = list(src_dir.rglob("*.java"))
        if java_files:
            self.log(f"反编译成功，生成 {len(java_files)} 个 Java 源文件")
            return src_dir
        self.log("反编译未生成任何 Java 文件")
        return None

    # ---- 字符串提取（带位置记录） ----
    def extract_java_strings(self, src_dir: Path) -> List[str]:
        """从 Java 源码提取字符串并记录位置 -> string_locations.json"""
        self.log("扫描 Java 字符串并记录位置...")
        strings_set = set()
        locations: Dict[str, List[Dict]] = {}
        class_p = re.compile(r'^\s*(?:public\s+)?(?:abstract\s+)?(?:final\s+)?class\s+(\w+)')
        method_p = re.compile(r'^\s*(?:public|private|protected|static|\s)+[\w<>\[\],\s]+\s+(\w+)\s*\(')
        for jf in src_dir.rglob("*.java"):
            try:
                lines = jf.read_text(encoding='utf-8').splitlines()
                current_class = "Unknown"
                current_method = "unknown"
                for line_no, line in enumerate(lines, 1):
                    cm = class_p.match(line)
                    if cm: current_class = cm.group(1)
                    mm = method_p.match(line)
                    if mm: current_method = mm.group(1)
                    for match in re.finditer(r'"((?:[^"\\]|\\.)*)"', line):
                        raw = match.group(1).replace('\\"','"').replace('\\n','\n').replace('\\t','\t').replace('\\\\','\\')
                        if raw.strip() and is_natural_language(raw):
                            strings_set.add(raw)
                            loc = {
                                "file": str(jf.relative_to(src_dir)),
                                "class": current_class,
                                "method": current_method,
                                "line": line_no
                            }
                            locations.setdefault(raw, []).append(loc)
            except: continue
        # 写入位置文件
        loc_path = self.output_dir / "string_locations.json"
        with open(loc_path, 'w', encoding='utf-8') as f:
            json.dump(locations, f, ensure_ascii=False, indent=2)
        self.log(f"  字符串位置已保存至 {loc_path.name}")
        return list(strings_set)

    def extract_strings_from_class_files(self) -> List[str]:
        """常量池直接提取（无位置信息）"""
        self.log("直接从 .class 常量池提取")
        strings = set()
        class_files = list(self.extract_dir.rglob("*.class"))
        self.log(f"  发现 {len(class_files)} 个 .class 文件")
        for cf in class_files:
            for s in extract_strings_from_class_file(cf):
                strings.add(s)
        return list(strings)

    # ---- 文本文件扫描 ----
    def scan_all_text_files(self) -> Dict[Path, List[str]]:
        self.log("扫描文本文件硬编码...")
        return {f: extract_strings_from_file(f) for f in self.extract_dir.rglob("*")
                if f.is_file() and f.suffix.lower() in TEXT_EXTENSIONS}

    def get_metadata_strings(self) -> List[str]:
        self.log(f"提取 {self.loader} 元数据字符串...")
        return extract_metadata_strings(self.extract_dir, self.loader)

    # ---- 输出与替换 ----
    def generate_outputs(self, translations: Dict[str, str], target_lang: str, mode: str = "pack"):
        self.log("生成输出文件...")
        # 统计
        translated_cnt = sum(1 for o,t in translations.items() if o != t)
        self.log(f"  翻译统计: {translated_cnt} / {len(translations)} 条成功翻译")
        # CSV
        csv_path = self.output_dir / "hardcoded_translations.csv"
        with open(csv_path, 'w', encoding='utf-8-sig') as f:
            f.write("原文,译文,是否翻译\n")
            for orig, trans in sorted(translations.items(), key=lambda x: x[0]):
                changed = "是" if orig != trans else "否"
                o = orig.replace('"', '""')
                t = trans.replace('"', '""')
                f.write(f'"{o}","{t}","{changed}"\n')
        # JSON 完整映射
        with open(self.output_dir / "hardcoded_translations.json", 'w', encoding='utf-8') as f:
            json.dump(translations, f, ensure_ascii=False, indent=2)
        # 资源包补丁
        if translated_cnt > 0:
            self._create_resourcepack_patch(translations, target_lang)
        else:
            self.log("  无已翻译条目，跳过资源包补丁")
        # 语言资源包
        self._create_lang_resource_pack(target_lang)
        # 安全替换
        if mode == "replace":
            self._apply_replacements_safe(translations)

    def _create_resourcepack_patch(self, translations, target_lang):
        pack_dir = self.output_dir / "resourcepack_patch"
        lang_dir = pack_dir / "assets" / "minecraft" / "lang"
        lang_dir.mkdir(parents=True, exist_ok=True)
        patch_data, key_mapping = {}, {}
        for orig, trans in translations.items():
            if orig != trans and trans.strip():
                key = f"hc.{hashlib.md5(orig.encode()).hexdigest()[:8]}"
                patch_data[key] = trans
                key_mapping[orig] = key
        # 写入语言文件
        with open(lang_dir / f"{target_lang}.json", 'w', encoding='utf-8') as f:
            json.dump(patch_data, f, ensure_ascii=False, indent=2)
        # 写入键映射
        with open(pack_dir / "key_mapping.json", 'w', encoding='utf-8') as f:
            json.dump(key_mapping, f, ensure_ascii=False, indent=2)
        # pack.mcmeta
        with open(pack_dir / "pack.mcmeta", 'w', encoding='utf-8') as f:
            json.dump({"pack": {"pack_format": self.pack_format, "description": f"Hardcoded translations for {self.jar_name}"}}, f)
        self.log(f"  ✓ resourcepack_patch/ (pack_format={self.pack_format})")

    def _create_lang_resource_pack(self, target_lang):
        lang_pack = self.output_dir / "lang_resourcepack"
        lang_pack.mkdir(exist_ok=True)
        for root, dirs, files in os.walk(self.extract_dir):
            for ff in files:
                if ff == f"{target_lang}.json":
                    src = Path(root) / ff
                    dst = lang_pack / src.relative_to(self.extract_dir)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        with open(lang_pack / "pack.mcmeta", 'w', encoding='utf-8') as f:
            json.dump({"pack": {"pack_format": self.pack_format, "description": "Language pack"}}, f)
        self.log(f"  ✓ lang_resourcepack/")

    def _apply_replacements_safe(self, translations):
        self.log("安全替换硬编码（仅白名单文件）...")
        modified = 0
        # 元数据替换（仅安全字段）
        if self.loader == "Fabric":
            if self._replace_fabric_metadata_safe(translations): modified += 1
        elif self.loader in ("Forge", "NeoForge"):
            if self._replace_toml_metadata_safe(translations): modified += 1
        # 文本文件
        for file_path, strings in self.scan_all_text_files().items():
            rel = file_path.relative_to(self.extract_dir).as_posix()
            if matches_any_pattern(rel, SAFE_REPLACE_BLACKLIST): continue
            if not matches_any_pattern(rel, SAFE_REPLACE_PATTERNS): continue
            changes = {s: translations[s] for s in strings if s in translations and translations[s] != s}
            if not changes: continue
            try:
                for enc in ['utf-8', 'gbk', 'latin-1']:
                    try:
                        content = file_path.read_text(encoding=enc)
                        break
                    except: continue
                else: continue
                new_content = content
                for old, new_text in changes.items():
                    new_content = new_content.replace(f'"{old}"', f'"{new_text}"')
                if new_content != content:
                    file_path.write_text(new_content, encoding=enc)
                    modified += 1
            except: pass
        self.log(f"  安全替换完成，修改了 {modified} 个文件")

    def _replace_fabric_metadata_safe(self, translations) -> bool:
        try:
            p = self.extract_dir / "fabric.mod.json"
            data = json.loads(p.read_text(encoding='utf-8'))
            changed = False
            safe = {"name", "description", "author", "contact", "credits"}
            def update(obj):
                nonlocal changed
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k in safe and isinstance(v, str) and v in translations and translations[v] != v:
                            obj[k] = translations[v]; changed = True
                        elif isinstance(v, (dict, list)): update(v)
                elif isinstance(obj, list):
                    for i, v in enumerate(obj):
                        if isinstance(v, str) and v in translations and translations[v] != v:
                            obj[i] = translations[v]; changed = True
                        elif isinstance(v, (dict, list)): update(v)
            update(data)
            if changed:
                p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
                self.log("  已更新 fabric.mod.json（安全字段）")
            return changed
        except: return False

    def _replace_toml_metadata_safe(self, translations) -> bool:
        try:
            p = self.extract_dir / LOADER_DETECTORS[self.loader]
            content = p.read_text(encoding='utf-8')
            new = content
            for old, t in translations.items():
                if old != t:
                    new = re.sub(rf'(displayName\s*=\s*)"{re.escape(old)}"', rf'\1"{t}"', new)
                    new = re.sub(rf'(description\s*=\s*)"{re.escape(old)}"', rf'\1"{t}"', new)
            if new != content:
                p.write_text(new, encoding='utf-8')
                self.log("  已更新 mods.toml（安全字段）")
                return True
        except: return False

    def repack_jar(self, target_lang: str):
        repacked = self.output_dir / f"{self.jar_name}_{target_lang}.jar"
        self.log(f"重打包 JAR: {repacked.name}")
        meta_inf = self.extract_dir / "META-INF"
        if meta_inf.exists():
            try: shutil.rmtree(meta_inf)
            except: pass
        with zipfile.ZipFile(repacked, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(self.extract_dir):
                for ff in files:
                    fp = Path(root) / ff
                    arc = str(fp.relative_to(self.extract_dir)).replace('\\', '/')
                    zf.write(fp, arc)
        self.log(f"  ✓ {repacked.name}")

    def cleanup(self):
        try: shutil.rmtree(self.temp_dir, ignore_errors=True)
        except: pass

# ===================== GUI =====================
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

class TranslatorGUI:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Minecraft Mod 全方位翻译工具 v5.0 Final")
        self.root.geometry("920x840")
        self.root.minsize(860, 680)
        self.style = ttk.Style()
        self.style.theme_use('clam')
        self.running = False
        self.cancel_requested = False
        self.mod = None
        self.worker = None
        self.java_available = ModTranslator.find_java() is not None
        self._build()
        self._center()
        if not self.java_available:
            self.skip_java_var.set(True)
            self.skip_java_check.configure(state=tk.DISABLED)
            self.java_status_label.config(text="⚠ 未检测到 Java", foreground="orange")

    def _center(self):
        self.root.update_idletasks()
        w, h = self.root.winfo_width(), self.root.winfo_height()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"+{(sw-w)//2}+{(sh-h)//2}")

    def _build(self):
        main = ttk.Frame(self.root, padding="10")
        main.pack(fill=tk.BOTH, expand=True)
        # 文件
        f1 = ttk.LabelFrame(main, text="📦 Mod 文件", padding="8"); f1.pack(fill=tk.X, pady=(0,8))
        ttk.Label(f1, text="JAR 文件:").grid(row=0, column=0, sticky=tk.W)
        self.jar_var = tk.StringVar()
        ttk.Entry(f1, textvariable=self.jar_var, width=55).grid(row=0, column=1, padx=5, sticky=tk.EW)
        ttk.Button(f1, text="浏览...", command=lambda: self._browse(self.jar_var, "JAR 文件", "*.jar")).grid(row=0, column=2)
        ttk.Label(f1, text="输出目录:").grid(row=1, column=0, sticky=tk.W, pady=(8,0))
        self.out_var = tk.StringVar(value=str(Path.home() / "translations_output"))
        ttk.Entry(f1, textvariable=self.out_var, width=55).grid(row=1, column=1, padx=5, pady=(8,0), sticky=tk.EW)
        ttk.Button(f1, text="浏览...", command=lambda: self._browse_dir(self.out_var)).grid(row=1, column=2, pady=(8,0))
        f1.columnconfigure(1, weight=1)
        # API
        f2 = ttk.LabelFrame(main, text="🔑 API 配置", padding="8"); f2.pack(fill=tk.X, pady=(0,8))
        ttk.Label(f2, text="API Key:").grid(row=0, column=0, sticky=tk.W)
        self.key_var = tk.StringVar()
        ke = ttk.Entry(f2, textvariable=self.key_var, width=45, show="*")
        ke.grid(row=0, column=1, padx=5, sticky=tk.EW)
        self.show_key = tk.BooleanVar()
        ttk.Checkbutton(f2, text="显示", variable=self.show_key, command=lambda: ke.configure(show="" if self.show_key.get() else "*")).grid(row=0, column=2)
        ttk.Label(f2, text="API 地址:").grid(row=1, column=0, sticky=tk.W, pady=(8,0))
        self.api_var = tk.StringVar(value=DEEPSEEK_API_BASE)
        ttk.Entry(f2, textvariable=self.api_var, width=55).grid(row=1, column=1, columnspan=2, padx=5, pady=(8,0), sticky=tk.EW)
        ttk.Label(f2, text="模型:").grid(row=2, column=0, sticky=tk.W, pady=(8,0))
        self.model_var = tk.StringVar(value=DEEPSEEK_MODEL)
        ttk.Combobox(f2, textvariable=self.model_var, width=40, values=["deepseek-chat","deepseek-reasoner","gpt-3.5-turbo"]).grid(row=2, column=1, columnspan=2, padx=5, pady=(8,0), sticky=tk.EW)
        f2.columnconfigure(1, weight=1)
        # 选项
        f3 = ttk.LabelFrame(main, text="⚙ 翻译选项", padding="8"); f3.pack(fill=tk.X, pady=(0,8))
        ttk.Label(f3, text="目标语言:").grid(row=0, column=0, sticky=tk.W)
        self.lang_var = tk.StringVar(value=DEFAULT_TARGET_LANG)
        ttk.Combobox(f3, textvariable=self.lang_var, width=10, values=["zh_cn","zh_tw","ja_jp","ko_kr"]).grid(row=0, column=1, sticky=tk.W, padx=5)
        ttk.Label(f3, text="MC 版本:").grid(row=0, column=2, sticky=tk.W, padx=(10,0))
        self.mc_var = tk.StringVar(value=DEFAULT_MC_VERSION)
        ttk.Combobox(f3, textvariable=self.mc_var, width=8, values=["1.21.8","1.21.4","1.21.3","1.20.6","1.20.4","1.20.1"]).grid(row=0, column=3, sticky=tk.W)
        ttk.Label(f3, text="每批:").grid(row=0, column=4, sticky=tk.W, padx=(10,0))
        self.batch_var = tk.IntVar(value=BATCH_SIZE)
        ttk.Spinbox(f3, from_=10, to=200, textvariable=self.batch_var, width=6).grid(row=0, column=5, sticky=tk.W)
        # 加载器 & Java 状态
        self.loader_var = tk.StringVar(value="加载器：--")
        ttk.Label(f3, textvariable=self.loader_var).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(8,0))
        jf = ttk.Frame(f3); jf.grid(row=1, column=2, columnspan=4, sticky=tk.W, pady=(8,0))
        self.skip_java_var = tk.BooleanVar(value=False)
        self.skip_java_check = ttk.Checkbutton(jf, text="跳过 Java 反编译", variable=self.skip_java_var)
        self.skip_java_check.pack(side=tk.LEFT, padx=(0,10))
        self.java_status_label = ttk.Label(jf, text="✓ Java" if self.java_available else "⚠ 无Java", foreground="green" if self.java_available else "orange")
        self.java_status_label.pack(side=tk.LEFT)
        # 替换 & 重打包
        cf = ttk.Frame(f3); cf.grid(row=2, column=0, columnspan=6, sticky=tk.W, pady=(8,0))
        self.replace_var = tk.BooleanVar()
        ttk.Checkbutton(cf, text="安全替换硬编码（白名单）", variable=self.replace_var).pack(side=tk.LEFT, padx=(0,20))
        self.repack_var = tk.BooleanVar()
        ttk.Checkbutton(cf, text="生成翻译后 JAR", variable=self.repack_var).pack(side=tk.LEFT)
        # 控制
        f4 = ttk.Frame(main); f4.pack(fill=tk.X, pady=(0,8))
        self.start_btn = ttk.Button(f4, text="▶  开始翻译", command=self._start, width=16); self.start_btn.pack(side=tk.LEFT, padx=(0,8))
        self.cancel_btn = ttk.Button(f4, text="✕  取消", command=self._cancel, state=tk.DISABLED, width=10); self.cancel_btn.pack(side=tk.LEFT)
        self.progress_var = tk.IntVar(); self.progress_bar = ttk.Progressbar(f4, variable=self.progress_var, mode='determinate')
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(15,0))
        self.status_var = tk.StringVar(value="就绪"); ttk.Label(f4, textvariable=self.status_var).pack(side=tk.RIGHT, padx=(10,0))
        # 日志
        f5 = ttk.LabelFrame(main, text="📋 运行日志", padding="5"); f5.pack(fill=tk.BOTH, expand=True)
        self.log_text = scrolledtext.ScrolledText(f5, height=16, wrap=tk.WORD, font=("Consolas",9), bg="#1e1e1e", fg="#d4d4d4")
        self.log_text.pack(fill=tk.BOTH, expand=True)
        for tag, col in [("success","#4ec9b0"),("warning","#dcdc37"),("error","#f44747"),("info","#569cd6")]:
            self.log_text.tag_configure(tag, foreground=col)

    def _browse(self, var, title, ext):
        path = filedialog.askopenfilename(title=title, filetypes=[(ext, ext), ("所有文件", "*.*")])
        if path: var.set(path)
    def _browse_dir(self, var):
        path = filedialog.askdirectory(title="选择输出目录")
        if path: var.set(path)

    def log(self, msg, level="info"):
        def w():
            self.log_text.insert(tk.END, f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n", level)
            self.log_text.see(tk.END)
        self.root.after(0, w)
    def set_status(self, text): self.root.after(0, lambda: self.status_var.set(text))
    def update_progress(self, cur, tot):
        pct = int(cur/tot*100) if tot>0 else 0
        self.root.after(0, lambda: self.progress_var.set(pct))

    def _start(self):
        jar = self.jar_var.get().strip()
        if not jar or not os.path.exists(jar):
            messagebox.showerror("错误", "请选择 JAR 文件"); return
        key = self.key_var.get().strip()
        if not key:
            messagebox.showerror("错误", "请输入 API Key"); return
        self.running = True; self.cancel_requested = False
        self.start_btn.configure(state=tk.DISABLED); self.cancel_btn.configure(state=tk.NORMAL)
        self.progress_var.set(0); self.log_text.delete(1.0, tk.END)
        self.log("="*55, "info"); self.log("  Minecraft Mod 全方位翻译工具 v5.0 Final", "info"); self.log("="*55, "info")
        self.worker = threading.Thread(target=self._run, daemon=True); self.worker.start()

    def _run(self):
        try:
            jar = self.jar_var.get().strip(); out = self.out_var.get().strip()
            key = self.key_var.get().strip(); api_base = self.api_var.get().strip()
            model = self.model_var.get().strip(); target_lang = self.lang_var.get().strip()
            mc_ver = self.mc_var.get().strip(); batch = self.batch_var.get()
            skip_java = self.skip_java_var.get(); replace = self.replace_var.get(); repack = self.repack_var.get()

            trans = DeepSeekTranslator(key, api_base, model)
            self.mod = ModTranslator(jar, out, log_callback=self.log, mc_version=mc_ver)
            self.mod.set_translator(trans)
            self.root.after(0, lambda: self.loader_var.set(f"加载器：{self.mod.loader}"))

            # 1. 语言文件
            if self.cancel_requested: return
            self.set_status("翻译语言文件...")
            self.log("\n【1/4】语言文件", "info")
            self.mod.translate_lang_files(target_lang)

            # 2. 处理 .class
            java_strings = []
            if not skip_java:
                if self.cancel_requested: return
                self.set_status("处理 .class...")
                self.log("\n【2/4】.class 处理", "info")
                src_dir = None
                if self.mod.java_cmd:
                    self.log("尝试 CFR 反编译...")
                    src_dir = self.mod.decompile()
                if src_dir:
                    java_strings = self.mod.extract_java_strings(src_dir)
                    self.log(f"反编译提取到 {len(java_strings)} 条（位置已记录）")
                else:
                    self.log("反编译失败或无 Java，使用常量池直接提取（无位置信息）")
                    java_strings = self.mod.extract_strings_from_class_files()
            else:
                self.log("\n【2/4】已跳过 .class 处理", "warning")

            # 3. 文本 + 元数据
            if self.cancel_requested: return
            self.set_status("扫描文本文件...")
            self.log("\n【3/4】文本与元数据", "info")
            text_map = self.mod.scan_all_text_files()
            meta_strs = self.mod.get_metadata_strings()
            all_text = set()
            for lst in text_map.values(): all_text.update(lst)
            all_hard = list(set(java_strings) | all_text | set(meta_strs))
            self.log(f"  合并后共 {len(all_hard)} 个唯一候选字符串")

            # 4. 翻译
            if all_hard and not self.cancel_requested:
                self.set_status("翻译硬编码...")
                self.log("\n【4/4】调用 DeepSeek 翻译", "info")
                translations = trans.translate_in_chunks(all_hard, batch, callback=self.update_progress)
                mode = "replace" if replace else "pack"
                self.mod.generate_outputs(translations, target_lang, mode)
            else:
                self.log("  无硬编码", "warning")
                self.mod._create_lang_resource_pack(target_lang)

            if repack and not self.cancel_requested:
                self.set_status("打包 JAR..."); self.mod.repack_jar(target_lang)

            self.set_status("完成！")
            self.log("\n✓ 所有任务完成！", "success"); self.progress_var.set(100)
            self.log(f"输出目录：{self.mod.output_dir}", "info")
        except Exception as e:
            self.log(f"\n✗ 错误：{e}", "error"); self.log(traceback.format_exc(), "error"); self.set_status("失败")
        finally:
            self.running = False
            self.root.after(0, lambda: self.start_btn.configure(state=tk.NORMAL))
            self.root.after(0, lambda: self.cancel_btn.configure(state=tk.DISABLED))
            if self.mod: self.mod.cleanup()

    def _cancel(self):
        if not self.running: return
        self.cancel_requested = True
        self.log("⚠ 正在取消...", "warning"); self.set_status("取消中..."); self.cancel_btn.configure(state=tk.DISABLED)

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._close); self.root.mainloop()
    def _close(self):
        if self.running:
            if messagebox.askyesno("确认", "翻译进行中，确定退出？"):
                self.cancel_requested = True; self.root.destroy()
        else: self.root.destroy()

# ===================== 命令行入口 =====================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-gui", action="store_true")
    parser.add_argument("--jar"); parser.add_argument("--api-key")
    parser.add_argument("--target-lang", default=DEFAULT_TARGET_LANG)
    parser.add_argument("--mc-version", default=DEFAULT_MC_VERSION)
    parser.add_argument("--output-dir", default="./translations_output")
    parser.add_argument("--skip-java", action="store_true")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--repack", action="store_true")
    args = parser.parse_args()

    if args.no_gui and args.jar and args.api_key:
        trans = DeepSeekTranslator(args.api_key)
        mod = ModTranslator(args.jar, args.output_dir, log_callback=print, mc_version=args.mc_version)
        mod.set_translator(trans)
        try:
            mod.translate_lang_files(args.target_lang)
            java_strs = []
            if not args.skip_java:
                src = mod.decompile() if mod.java_cmd else None
                if src:
                    java_strs = mod.extract_java_strings(src)
                else:
                    java_strs = mod.extract_strings_from_class_files()
            text_map = mod.scan_all_text_files()
            all_strs = list(set(java_strs) | {s for v in text_map.values() for s in v} | set(mod.get_metadata_strings()))
            if all_strs:
                translations = trans.translate_in_chunks(all_strs)
                mode = "replace" if args.replace else "pack"
                mod.generate_outputs(translations, args.target_lang, mode)
            if args.repack:
                mod.repack_jar(args.target_lang)
            print(f"完成 → {mod.output_dir}  加载器: {mod.loader}")
        finally:
            mod.cleanup()
    else:
        app = TranslatorGUI()
        app.run()

if __name__ == "__main__":
    main()
