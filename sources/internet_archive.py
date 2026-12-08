from urllib.parse import quote, urlencode

from license_policy import identify_license
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.base import SourceError, get_json


class InternetArchiveConnector:
    name = "internet_archive"
    search_endpoint = "https://archive.org/advancedsearch.php"
    metadata_endpoint = "https://archive.org/metadata/"
    download_endpoint = "https://archive.org/download/"
    audio_extensions = {
        ".aif",
        ".aiff",
        ".flac",
        ".m4a",
        ".mp3",
        ".oga",
        ".ogg",
        ".opus",
        ".wav",
        ".webm",
    }

    def search(self, request: TrackRequest) -> list[Candidate]:
        query = (
            f'mediatype:audio AND title:("{_escape_query(request.title)}") '
            f'AND creator:("{_escape_query(request.artist)}")'
        )
        params = urlencode(
            [
                ("q", query),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
                ("fl[]", "licenseurl"),
                ("rows", "10"),
                ("output", "json"),
            ]
        )
        response = get_json(f"{self.search_endpoint}?{params}", self.name)
        search_response = response.get("response")
        documents = search_response.get("docs") if isinstance(search_response, dict) else None
        if not isinstance(documents, list):
            raise SourceError(self.name, "invalid_response", "Internet Archive returned no document list.")
        candidates = []
        failures = []
        for item in documents:
            if not isinstance(item, dict):
                continue
            identifier = item.get("identifier")
            title = item.get("title")
            if not isinstance(identifier, str) or not isinstance(title, str):
                continue
            try:
                candidates.append(self._candidate_for_item(item, identifier, title))
            except SourceError as exc:
                candidates.extend(exc.candidates)
                failures.append(exc)
        if failures:
            details = "; ".join(str(failure) for failure in failures)
            raise SourceError(
                self.name,
                failures[0].code,
                details,
                candidates=candidates,
            )
        return candidates

    def _candidate_for_item(self, item: dict, identifier: str, title: str) -> Candidate:
        creators = item.get("creator", [])
        if isinstance(creators, str):
            creators = [creators]
        if not isinstance(creators, list):
            creators = []
        creators = [creator for creator in creators if isinstance(creator, str)]
        creator = creators[0] if creators else None
        page_url = f"https://archive.org/details/{quote(identifier, safe='')}"
        license_url = _first_string(item.get("licenseurl"))
        recognized = identify_license(license_url)

        try:
            metadata = get_json(
                f"{self.metadata_endpoint}{quote(identifier, safe='')}",
                self.name,
            )
        except SourceError as exc:
            candidate = Candidate(
                source=self.name,
                source_id=identifier,
                title=title,
                artist=creator,
                creator=creator,
                page_url=page_url,
                download_url=None,
                permission=DownloadPermission(
                    PermissionState.UNKNOWN,
                    f"Could not verify item metadata: {exc.code}",
                    license_url=license_url,
                    evidence_url=page_url,
                ),
            )
            raise SourceError(
                self.name,
                exc.code,
                f"Could not verify item {identifier}: {exc}",
                candidates=[candidate],
            ) from exc

        item_metadata = metadata.get("metadata")
        files = metadata.get("files")
        if not isinstance(item_metadata, dict) or not isinstance(files, list):
            raise SourceError(
                self.name,
                "invalid_response",
                f"Internet Archive returned malformed metadata for {identifier}.",
                candidates=[
                    Candidate(
                        source=self.name,
                        source_id=identifier,
                        title=title,
                        artist=creator,
                        creator=creator,
                        page_url=page_url,
                        download_url=None,
                        permission=DownloadPermission(
                            PermissionState.UNKNOWN,
                            "Item metadata or file list was malformed.",
                            license_name=recognized[0] if recognized else None,
                            license_url=license_url,
                            evidence_url=page_url,
                        ),
                    )
                ],
            )
        license_url = _first_string(item_metadata.get("licenseurl")) or license_url
        recognized = identify_license(license_url)
        audio_file = _audio_file(files, self.audio_extensions)
        if not recognized:
            permission = DownloadPermission(
                PermissionState.UNKNOWN,
                "No recognized explicit license is present in item metadata.",
                license_url=license_url,
                evidence_url=page_url,
            )
            download_url = None
        elif not audio_file:
            permission = DownloadPermission(
                PermissionState.DENIED,
                "No public audio file in a supported format was found.",
                license_name=recognized[0],
                license_url=license_url,
                evidence_url=page_url,
            )
            download_url = None
        elif _is_true(item_metadata.get("access-restricted-item")) or _is_true(
            item_metadata.get("is_dark")
        ):
            permission = DownloadPermission(
                PermissionState.DENIED,
                "Internet Archive marks this item as access-restricted.",
                license_name=recognized[0],
                license_url=license_url,
                evidence_url=page_url,
            )
            download_url = None
        else:
            permission = DownloadPermission(
                PermissionState.ALLOWED,
                f"Uploader metadata declares this license. {recognized[1]}",
                license_name=recognized[0],
                license_url=license_url,
                evidence_url=page_url,
            )
            quoted_file = "/".join(
                quote(part, safe="") for part in audio_file.split("/")
            )
            download_url = (
                f"{self.download_endpoint}{quote(identifier, safe='')}/{quoted_file}"
            )

        return Candidate(
            source=self.name,
            source_id=identifier,
            title=title,
            artist=creator,
            creator=creator,
            page_url=page_url,
            download_url=download_url,
            permission=permission,
            attribution=f"{creator} — {title}" if creator else title,
            duration_seconds=_positive_int(item_metadata.get("runtime")),
        )


def _escape_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _first_string(value) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, str) and value else None


def _is_true(value) -> bool:
    return value is True or str(value).lower() in {"1", "true", "yes"}


def _audio_file(files: list, extensions: set[str]) -> str | None:
    for file_info in files:
        if not isinstance(file_info, dict):
            continue
        name = file_info.get("name", "")
        is_private = str(file_info.get("private", "")).lower() in {
            "1",
            "true",
            "yes",
        }
        if is_private or not isinstance(name, str):
            continue
        path_parts = name.split("/")
        if "\\" in name or any(part in {"", ".", ".."} for part in path_parts):
            continue
        if any(name.lower().endswith(extension) for extension in extensions):
            return name
    return None


def _positive_int(value) -> int | None:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None
