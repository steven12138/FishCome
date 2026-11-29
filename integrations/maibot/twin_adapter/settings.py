from maibot_sdk import Field, PluginConfigBase


class PluginSettings(PluginConfigBase):
    enabled: bool = Field(default=True, description="连接 Twin bridge")
    config_version: str = "0.1.0"


class TwinSettings(PluginConfigBase):
    bridge_url: str = Field(default="http://127.0.0.1:8768", description="Twin bridge 地址（只监听本机）")
    token_file: str = Field(default="", description="Twin 数据目录下的 brain-token 文件路径")
    platform: str = Field(default="wechat", description="Twin 通道名，也作为麦麦里的平台名")
    reconnect_seconds: float = Field(default=3, ge=1, le=60, description="断线重连间隔（秒）")


class Settings(PluginConfigBase):
    plugin: PluginSettings = Field(default_factory=PluginSettings)
    twin: TwinSettings = Field(default_factory=TwinSettings)
