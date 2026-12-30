"""生成只含运行文件、许可证和说明的可复现安装包。"""

import hashlib
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "astrbot_plugin_group_card_reminder"
FILES = (
    "__init__.py",
    "main.py",
    "_conf_schema.json",
    "metadata.yaml",
    "LICENSE",
    "README.md",
    "card_rules.py",
    "daily_state.py",
    "pyproject.toml",
)


def main():
    metadata = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    version = re.search(r"^version:\s*(v\d+\.\d+\.\d+)\s*$", metadata, re.MULTILINE)
    if not version or f"name: {NAME}" not in metadata.splitlines():
        raise ValueError("请检查 metadata.yaml 的名称与版本号")
    target = ROOT.parent / f"{NAME}_{version[1]}.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for filename in sorted(FILES):
            info = zipfile.ZipInfo(f"{NAME}/{filename}")
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (ROOT / filename).read_bytes(), zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() or sorted(archive.namelist()) != sorted(f"{NAME}/{f}" for f in FILES):
            raise RuntimeError("ZIP 文件损坏或结构不符")
        for filename in FILES:
            if archive.read(f"{NAME}/{filename}") != (ROOT / filename).read_bytes():
                raise RuntimeError(f"打包后内容不符：{filename}")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    print(f"{target.name}  SHA-256 {digest}  {len(FILES)} files")


if __name__ == "__main__":
    main()
