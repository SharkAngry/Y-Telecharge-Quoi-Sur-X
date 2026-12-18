import os

from sources.internet_archive import InternetArchiveConnector
from sources.jamendo import JamendoConnector
from sources.openverse import OpenverseConnector
from sources.youtube_ytdlp import YouTubeYtDlpConnector


def default_connectors():
    return [
        YouTubeYtDlpConnector(),
        JamendoConnector(os.getenv("JAMENDO_CLIENT_ID")),
        InternetArchiveConnector(),
        OpenverseConnector(),
    ]
