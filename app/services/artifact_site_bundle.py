"""Stage the routes and assets of one dedicated Next application, outside the live tree."""
from pathlib import Path
import hashlib
import re
import shutil

from scripts.scope_classifier import classify

_IGNORE = shutil.ignore_patterns(".*", "_server", "__pycache__", "node_modules", "*.bak", "*.tmp")
_SOURCE = {".ts", ".tsx", ".js", ".jsx", ".json", ".css", ".mjs", ".mdx"}


def _copy(source: Path, dest: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, dest, dirs_exist_ok=True, ignore=_IGNORE)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)


def stage_site(frontend: Path, slug: str, dest: Path, content: Path) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        raise ValueError("Invalid dedicated site slug")
    source = content / "src/app/artifacts" / slug
    if not (source / "page.tsx").is_file():
        raise FileNotFoundError(source / "page.tsx")

    def copy(relative: str) -> None:
        _copy(frontend / relative, dest / relative)

    for name in ("package.json", "package-lock.json"):
        _copy(content / name, dest / name)
    for name in (".npmrc", "tools", "next.config.ts", "tsconfig.json",
                 "postcss.config.mjs", "scripts", "worker"):
        copy(name)
    # Only the application route tree creates public URLs. Keep shared imports at their
    # original paths, including hooks and providers used by customer tools.
    for folder in (frontend / "src").iterdir():
        if folder.is_dir() and folder.name != "app":
            copy("src/" + folder.name)
    for name in ("layout.tsx", "globals.css", "global-error.tsx", "not-found.tsx",
                 "favicon.ico", "robots.ts", "sitemap.ts", "artifacts/layout.tsx",
                 "artifacts/_seo", "artifacts/[slug]"):
        copy("src/app/" + name)
    _copy(source, dest / "src/app/artifacts" / slug)
    (dest / "src/app/artifact-sources.css").write_text(
        f'@source "./artifacts/{slug}/**/*.{{ts,tsx,js,jsx,mdx}}";\n', encoding="utf-8")
    site_code = "\n".join(p.read_text(encoding="utf-8") for p in (dest / "src/app/artifacts" / slug).rglob("*")
                          if p.is_file() and p.suffix in _SOURCE)
    if re.search(r"""['"`]/(?:login|register)(?:[/?#'"`]|$)""", site_code):
        for route in ("login", "register"):
            if not (source / route / "page.tsx").is_file():
                copy("src/app/" + route)
    for api in (content / "src/app/api").iterdir():
        if not api.is_dir():
            continue
        referenced = re.search(r"/api/" + re.escape(api.name) + r"""(?:[/?'"`]|$)""", site_code)
        if api.name != "v1" and (api.name == slug or referenced):
            _copy(api, dest / "src/app/api" / api.name)
    for route in (frontend / "src/app/api/v1").rglob("route.ts"):
        prefix = route.parent.relative_to(frontend / "src/app").as_posix().split("/[", 1)[0]
        if prefix in site_code or prefix == "api/v1/inspector-overrides/public":
            _copy(route.parent, dest / route.parent.relative_to(frontend))
    # Preserve explicitly referenced shared public folders as well as legacy ownership
    # names (e.g. kikkawa). Never copy another customer's entire public/artifacts tree.
    for asset in (content / "public").iterdir():
        if asset.name.startswith(".") or asset.name == "artifacts":
            continue
        relative = "public/" + asset.name
        scope = classify("frontend/" + relative + ("/asset" if asset.is_dir() else ""))
        if (scope.name == slug or re.search(r"""['"`(=]/""" + re.escape(asset.name) + r"""(?:[/?"'`)]|$)""", site_code)
                or asset.name in {"manifest.json", "icon-192x192.png", "icon-512x512.png", "audio-worklet-processor.js"}):
            _copy(asset, dest / relative)
    public_site = content / "public/artifacts" / slug
    if public_site.is_dir():
        _copy(public_site, dest / "public/artifacts" / slug)


def bundle_digest(directory: Path, configuration: str) -> str:
    digest = hashlib.sha256(configuration.encode())
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(directory).as_posix().encode() + b"\0")
            with path.open("rb") as stream:
                file_hash = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    file_hash.update(chunk)
                digest.update(file_hash.digest())
    return digest.hexdigest()
