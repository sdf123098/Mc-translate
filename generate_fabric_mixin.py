#!/usr/bin/env python3
"""
自动生成 Fabric Mixin 硬编码翻译补丁（修正版 - 字符串转义）
"""

import json, os, sys, shutil, argparse
from pathlib import Path
from typing import Dict, List

PACK_FORMAT_MAP = {
    "1.20.1": 15, "1.20.2": 18, "1.20.3": 18, "1.20.4": 18,
    "1.20.5": 24, "1.20.6": 24,
    "1.21": 34, "1.21.1": 34,
    "1.21.2": 42, "1.21.3": 42,
    "1.21.4": 45,
    "1.21.5": 46,
    "1.21.8": 64
}

DEFAULT_MC_VERSION = "1.21.8"   # 请改为你的实际 MC 版本！
DEFAULT_FABRIC_LOADER = "0.16.0"

def load_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)

def get_pack_format(mc_version: str) -> int:
    if mc_version in PACK_FORMAT_MAP:
        return PACK_FORMAT_MAP[mc_version]
    prefix = ".".join(mc_version.split(".")[:2])
    for ver, fmt in PACK_FORMAT_MAP.items():
        if ver.startswith(prefix):
            return fmt
    return max(PACK_FORMAT_MAP.values())

def escape_java_string(s: str) -> str:
    """将任意字符串转义为合法的 Java 双引号字符串字面量"""
    s = s.replace('\\', '\\\\')   # 反斜杠必须最先处理
    s = s.replace('"', '\\"')
    s = s.replace('\n', '\\n')
    s = s.replace('\r', '\\r')
    s = s.replace('\t', '\\t')
    return s

def main(translations_dir: Path, output_project: Path, mc_version: str):
    translations_dir = translations_dir.resolve()
    output_project = output_project.resolve()

    key_map_path = translations_dir / "resourcepack_patch" / "key_mapping.json"
    trans_path = translations_dir / "hardcoded_translations.json"
    lang_path = translations_dir / "resourcepack_patch" / "assets" / "minecraft" / "lang" / "zh_cn.json"

    missing = []
    for p in [key_map_path, trans_path, lang_path]:
        if not p.exists():
            missing.append(str(p))
    if missing:
        print("❌ 缺少必要文件：")
        for m in missing:
            print(f"   - {m}")
        sys.exit(1)

    key_mapping: Dict[str, str] = load_json(key_map_path)
    translations: Dict[str, str] = load_json(trans_path)

    if not key_mapping:
        print("❌ key_mapping.json 为空。")
        sys.exit(1)

    pack_format = get_pack_format(mc_version)
    print(f"✓ Minecraft {mc_version} (pack_format={pack_format})")

    # 字符串位置（可选）
    loc_path = translations_dir / "string_locations.json"
    locations: Dict[str, list] = {}
    if loc_path.exists():
        locations = load_json(loc_path)
        print("✓ 已读取 string_locations.json")
    else:
        print("⚠ 未找到 string_locations.json，使用通用目标类 net.minecraft.client.MinecraftClient")

    # 按目标类分组
    class_map: Dict[str, Dict[str, List[tuple]]] = {}
    for original, key in key_mapping.items():
        loc_list = locations.get(original)
        if not loc_list:
            loc_list = [{"class": "net.minecraft.client.MinecraftClient", "method": "run"}]
        for loc in loc_list:
            clazz = loc.get("class", "net.minecraft.client.MinecraftClient")
            method = loc.get("method", "run")
            group = class_map.setdefault(clazz, {})
            ml = group.setdefault(method, [])
            ml.append((original, key))

    # 创建项目结构
    output_project.mkdir(parents=True, exist_ok=True)
    java_pkg = "com.example.mixin"
    java_dir = output_project / "src/main/java" / java_pkg.replace('.', '/')
    java_dir.mkdir(parents=True, exist_ok=True)
    res_dir = output_project / "src/main/resources"
    res_dir.mkdir(parents=True, exist_ok=True)

    mixin_config = {
        "required": True,
        "package": java_pkg,
        "compatibilityLevel": "JAVA_17",
        "client": [],
        "server": []
    }

    for clazz, methods in class_map.items():
        safe_name = clazz.replace('.', '_') + "Mixin"
        mixin_config["client"].append(f"{java_pkg}.{safe_name}")
        code = generate_mixin_class(java_pkg, clazz, methods)
        (java_dir / f"{safe_name}.java").write_text(code, encoding='utf-8')
        print(f"  生成 Mixin: {safe_name}.java")

    with open(res_dir / "mixins.hardcoded_patch.json", 'w', encoding='utf-8') as f:
        json.dump(mixin_config, f, indent=2)

    # 资源包
    rp_src = translations_dir / "resourcepack_patch"
    rp_dst = res_dir / "resourcepack_patch"
    if rp_dst.exists():
        shutil.rmtree(rp_dst)
    shutil.copytree(rp_src, rp_dst)
    pack_meta = rp_dst / "pack.mcmeta"
    if pack_meta.exists():
        meta = load_json(pack_meta)
        meta["pack"]["pack_format"] = pack_format
        with open(pack_meta, 'w', encoding='utf-8') as f:
            json.dump(meta, f, indent=2)

    # 构建文件
    build_gradle = f"""
plugins {{
    id 'fabric-loom' version '1.6.9'
    id 'maven-publish'
}}

sourceCompatibility = JavaVersion.VERSION_21
targetCompatibility = JavaVersion.VERSION_21

archivesBaseName = "hardcoded_patch"
version = "1.0.0"
group = "com.example"

repositories {{
    mavenCentral()
    maven {{ url 'https://maven.fabricmc.net/' }}
}}

dependencies {{
    minecraft "com.mojang:minecraft:{mc_version}"
    mappings "net.fabricmc:yarn:{mc_version}+build.1:v2"
    modImplementation "net.fabricmc:fabric-loader:{DEFAULT_FABRIC_LOADER}"
}}

processResources {{
    inputs.property "version", project.version
    filesMatching("fabric.mod.json") {{
        expand "version": project.version
    }}
}}
"""
    (output_project / "build.gradle").write_text(build_gradle, encoding='utf-8')
    (output_project / "settings.gradle").write_text(
        "pluginManagement {\n" +
        "    repositories {\n" +
        "        maven { url 'https://maven.fabricmc.net/' }\n" +
        "        gradlePluginPortal()\n" +
        "    }\n" +
        "}\n" +
        "rootProject.name = 'hardcoded_patch'\n",
        encoding='utf-8')
    (output_project / "gradle.properties").write_text("org.gradle.jvmargs=-Xmx2G\n", encoding='utf-8')

    print(f"\n✓ 项目已生成至: {output_project}")
    print("后续：将 gradlew 和 gradle/ 放入项目 → gradlew build")

def generate_mixin_class(package: str, target_class: str, methods: Dict[str, List[tuple]]) -> str:
    lines = [
        f"package {package};",
        "",
        "import net.fabricmc.api.EnvType;",
        "import net.fabricmc.api.Environment;",
        "import net.minecraft.client.resource.language.I18n;",
        "import org.spongepowered.asm.mixin.Mixin;",
        "import org.spongepowered.asm.mixin.injection.Constant;",
        "import org.spongepowered.asm.mixin.injection.ModifyConstant;",
        "",
        "@Environment(EnvType.CLIENT)",
        f"@Mixin(targets = \"{target_class}\", remap = false)",
        f"public class {target_class.replace('.', '_')}Mixin {{"
    ]
    for method, entries in methods.items():
        for original, key in entries:
            # 安全转义
            escaped_original = escape_java_string(original)
            escaped_key = escape_java_string(key)
            mname = f"m{abs(hash(original + key))}"
            lines.append(
                f"    @ModifyConstant(method = \"{method}\", "
                f"constant = @Constant(stringValue = \"{escaped_original}\"), remap = false)"
            )
            lines.append(f"    private String modify_{mname}(String orig) {{")
            lines.append(f"        return I18n.translate(\"{escaped_key}\");")
            lines.append(f"    }}")
            lines.append("")
    lines.append("}")
    return "\n".join(lines)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成 Fabric Mixin 硬编码翻译补丁")
    parser.add_argument("--translations-dir", required=True)
    parser.add_argument("--output-project", default="./fabric_hardcoded_patch")
    parser.add_argument("--mc-version", default=DEFAULT_MC_VERSION)
    parser.add_argument("--pack-format", type=int, default=-1)
    args = parser.parse_args()
    if args.pack_format != -1:
        PACK_FORMAT_MAP[args.mc_version] = args.pack_format
    main(Path(args.translations_dir), Path(args.output_project), args.mc_version)