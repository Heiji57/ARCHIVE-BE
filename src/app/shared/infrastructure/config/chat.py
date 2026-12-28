from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class DiscordConfig(BaseSettings):
    """Discord 연동. 모두 비어 있어도 서버는 뜬다 — 연동만 `available: false`."""

    model_config = SettingsConfigDict(env_prefix="DISCORD_", env_file=".env", extra="ignore")

    application_id: str = ""
    public_key: str = ""  # interactions 서명 검증(hex)
    bot_token: SecretStr = SecretStr("")
    client_secret: SecretStr = SecretStr("")
    redirect_uri: str = ""
    guild_id: str = ""  # 선택 — 있으면 연결 때 이 서버에 가입시킨다(guilds.join)

    @property
    def available(self) -> bool:
        return all(
            (
                self.application_id,
                self.public_key,
                self.bot_token.get_secret_value(),
                self.client_secret.get_secret_value(),
                self.redirect_uri,
            )
        )
