#!/usr/bin/env python3
"""Package cursor-extension/ into a standard .vsix archive with zero npm dependencies."""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

EXT_DIR = Path(__file__).resolve().parent
PKG = json.loads((EXT_DIR / "package.json").read_text(encoding="utf-8"))

PUBLISHER = PKG["publisher"]
NAME = PKG["name"]
VERSION = PKG["version"]
DISPLAY_NAME = PKG.get("displayName", NAME)
DESCRIPTION = PKG.get("description", "")

DEFAULT_OUT = EXT_DIR / f"{PUBLISHER}.{NAME}-{VERSION}.vsix"

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".md" ContentType="text/markdown"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
"""

VSIX_MANIFEST_XML = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{NAME}" Version="{VERSION}" Publisher="{PUBLISHER}"/>
    <DisplayName>{DISPLAY_NAME}</DisplayName>
    <Description xml:space="preserve">{DESCRIPTION}</Description>
    <Categories>Other</Categories>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{PKG['engines']['vscode']}"/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="ui"/>
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>
  </Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>
  </Assets>
</PackageManifest>
"""

FILES = ["package.json", "extension.js", "README.md"]


def build_vsix(out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("extension.vsixmanifest", VSIX_MANIFEST_XML)
        for rel in FILES:
            zf.write(EXT_DIR / rel, arcname=f"extension/{rel}")
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Termtime Cursor extension VSIX.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output .vsix file path")
    args = parser.parse_args(argv)
    built = build_vsix(args.out)
    print(f"Built {built}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
