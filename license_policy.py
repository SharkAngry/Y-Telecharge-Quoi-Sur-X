from urllib.parse import urlparse


_LICENSE_CODES = {
    "by",
    "by-sa",
    "by-nd",
    "by-nc",
    "by-nc-sa",
    "by-nc-nd",
}
_LICENSE_VERSIONS = {"1.0", "2.0", "2.5", "3.0", "4.0"}


def identify_license(value: str | None) -> tuple[str, str] | None:
    if not value:
        return None

    license_id = value.strip().lower()
    if license_id in {"cc0", "cc-zero"}:
        return "CC0", "Public-domain dedication"
    if license_id in {"pdm", "public-domain"}:
        return "Public Domain Mark", "Public-domain work"

    parsed = urlparse(license_id if "://" in license_id else "")
    if parsed.scheme not in {"http", "https"}:
        return None
    host = parsed.netloc.removeprefix("www.")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if host != "creativecommons.org":
        return None

    if len(parts) == 3 and parts[0] == "licenses":
        code, version = parts[1], parts[2]
        if code not in _LICENSE_CODES or version not in _LICENSE_VERSIONS:
            return None
        conditions = _conditions_for(code)
        return f"CC {code.upper()} {version}", conditions

    if parts == ["publicdomain", "zero", "1.0"]:
        return "CC0 1.0", "Public-domain dedication"
    if parts == ["publicdomain", "mark", "1.0"]:
        return "Public Domain Mark 1.0", "Public-domain work"
    return None


def _conditions_for(code: str) -> str:
    conditions = ["Attribution required"]
    if "nc" in code:
        conditions.append("Non-commercial use only")
    if "nd" in code:
        conditions.append("No derivatives; keep the recording unchanged")
    if "sa" in code:
        conditions.append("Share adaptations under the same license")
    return "; ".join(conditions)
