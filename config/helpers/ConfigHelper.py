import os

class ConfigHelper:

    def __init__(self):
        self.ollama_api_url = os.environ.get("OLLAMA_API_URL")
        self.ollama_port = os.environ.get("OLLAMA_PORT")
        self.voice = os.environ.get("VOICE")
        self.server_address = os.environ.get("SERVER_ADDRESS")
        self.server_port = os.environ.get("SERVER_PORT")
        self.offload_level = int(os.environ.get("OFFLOAD_LEVEL"))
        self.whisper_model = os.environ.get("WHISPER_MODEL")
        self.whisper_precision = os.environ.get("WHISPER_PRECISION")
        self.sensorysynch_api_url = os.environ.get("SENSORYSYNCH_API_URL", "127.0.0.1")
        self.sensorysynch_api_port = os.environ.get("SENSORYSYNCH_API_PORT", "8007")
        # Pasta com os vídeos 360 já presentes no servidor (ex.: SensorySynch360-open/app/editor/media)
        self.sensorysynch_video_dir = os.environ.get("SENSORYSYNCH_VIDEO_DIR")
    def show_config(self):

        print(self.ollama_api_url)
        print(self.ollama_port)
        print(self.voice)
        print(self.server_address)
        print(self.server_port)
        print(self.offload_level)
        print(self.whisper_model)
        print(self.whisper_precision)

