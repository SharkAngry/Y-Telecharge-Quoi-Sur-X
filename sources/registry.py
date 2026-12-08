import os

from sources.internet_archive import InternetArchiveConnector
from sources.jamendo import JamendoConnector
from sources.openverse import OpenverseConnector
from sources.youtube_api import YouTubeApiConnector


def default_connectors():
    return [
        YouTubeApiConnector(os.getenv("YOUTUBE_API_KEY")),
        JamendoConnector(os.getenv("JAMENDO_CLIENT_ID")),
        InternetArchiveConnector(),
        OpenverseConnector(),
    ]
