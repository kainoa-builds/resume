from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    data_dir: Path = Path(__file__).resolve().parent.parent / "data"

    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"

    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"
    # How hard Claude thinks: low | medium | high | xhigh | max. Empty = model default.
    anthropic_effort: str = "medium"

    # Which AI to use when both keys are set: "anthropic" or "openai".
    # Empty = Claude if ANTHROPIC_API_KEY is set, otherwise OpenAI.
    ai_provider: str = ""

    # When true, skip the LLM and fill from the bank deterministically (offline demo).
    mock_llm: bool = False

    # Compose `tex` sidecar (set in docker-compose.yml). Empty skips PDF.
    tex_compile_url: str = ""

    # Optional cloud copy in Supabase (see supabase/README section in README.md).
    supabase_url: str = ""
    supabase_secret_key: str = ""

    # Matches page: read LinkedIn job alerts from one Gmail label (IMAP + app password).
    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_label: str = "Job Alerts"
    gmail_imap_host: str = "imap.gmail.com"
    # How often to check for new alerts while the app runs. 0 = only when you press Check now.
    matches_check_hours: float = 6

    demo_booking_url: str = ""
    demo_video_url: str = ""

    @field_validator("gmail_address", "gmail_app_password", "gmail_label", mode="before")
    @classmethod
    def _clean_plain(cls, v):
        return v.strip().strip('"').strip("'").strip() if isinstance(v, str) else v

    @field_validator("anthropic_api_key", "openai_api_key", "anthropic_model", mode="before")
    @classmethod
    def _clean(cls, v):
        # Forgive keys pasted with spaces or quotes around them.
        if isinstance(v, str):
            v = v.strip().strip('"').strip("'").strip()
            return v or None
        return v

    @property
    def experience_bank_path(self) -> Path:
        return self.data_dir / "experience_bank.yaml"

    @property
    def background_path(self) -> Path:
        return self.data_dir / "background.md"

    @property
    def profile_path(self) -> Path:
        # Personal notes saved from the Profile page. Lives in data/ (bind-mounted
        # in Docker, so it survives rebuilds) and is git-ignored.
        return self.data_dir / "profile.md"

    @property
    def profile_json_path(self) -> Path:
        # Structured profile (roles > projects + general notes). Git-ignored.
        return self.data_dir / "profile.json"

    @property
    def applications_dir(self) -> Path:
        # One folder per saved application (job link + exact files used). Git-ignored.
        return self.data_dir / "applications"

    @property
    def matches_path(self) -> Path:
        # Jobs found from LinkedIn alerts, shown on the Matches page. Git-ignored.
        return self.data_dir / "matches.json"

    @property
    def resume_template_path(self) -> Path:
        return self.data_dir / "resume_template.tex"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    def provider(self) -> str | None:
        if self.mock_llm:
            return "mock"
        choice = self.ai_provider.strip().lower()
        if choice == "openai" and self.openai_api_key:
            return "openai"
        if self.anthropic_api_key:
            return "anthropic"
        if self.openai_api_key:
            return "openai"
        return None


settings = Settings()
