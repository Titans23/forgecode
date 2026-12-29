'''Environment-backed ForgeCode configuration.'''

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from dotenv import dotenv_values, load_dotenv, set_key


DEFAULT_ANTHROPIC_BASE_URL = 'https://api.anthropic.com'
DEFAULT_MODEL_MAX_TOKENS = 65_536
DEFAULT_MODEL_CONTEXT_WINDOW = 262_144
DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS = 120.0
FORGECODE_ENV_PATH = Path.home() / '.forge' / '.env'
USER_CONFIG_TEMPLATE = (
    '# ForgeCode user configuration. Run: forge config setup\n'
    '# Priority: process environment > project .env > this file.\n'
    '# FORGE_PROVIDER=anthropic\n'
    '# FORGE_MODEL=your-model-id\n'
    '# FORGE_API_KEY=your-api-key\n'
    '# FORGE_BASE_URL=https://your-provider-endpoint\n'
)
USER_MODEL_FIELDS = {
    'FORGE_PROVIDER', 'FORGE_MODEL', 'FORGE_API_KEY', 'FORGE_BASE_URL',
    'FORGE_REASONING_EFFORT', 'MODEL_MAX_TOKENS', 'MODEL_CONTEXT_WINDOW',
    'MODEL_REQUEST_TIMEOUT_SECONDS',
}


class ConfigurationError(ValueError):
    '''Raised when ForgeCode model configuration is incomplete or invalid.'''


def model_environment(project_env: Path | None = None,
                      overrides: Mapping[str, str] | None = None, *, normalize_aliases=True) -> dict[str, str]:
    """Merge the shared user/project/process/explicit model configuration."""
    project_env = project_env or Path.cwd() / '.env'
    layers = [read_user_config(),
              dotenv_values(project_env) if project_env.is_file() else {},
              dict(os.environ), dict(overrides or {})]
    source = {key: value for layer in layers for key, value in layer.items() if value is not None}
    if not normalize_aliases:
        return source
    provider = source.get('FORGE_PROVIDER', 'anthropic')
    aliases = [('FORGE_API_KEY', {'anthropic': 'ANTHROPIC_API_KEY', 'openai_responses': 'OPENAI_API_KEY',
                                 'deepseek': 'DEEPSEEK_API_KEY', 'openai_chat': 'OPENAI_API_KEY', 'gemini': 'GEMINI_API_KEY'}.get(provider)),
               ('FORGE_MODEL', 'MODEL_ID'),
               ('FORGE_BASE_URL', {'anthropic': 'ANTHROPIC_BASE_URL', 'openai_responses': 'OPENAI_BASE_URL',
                                  'deepseek': 'DEEPSEEK_BASE_URL', 'openai_chat': 'OPENAI_BASE_URL', 'gemini': 'GEMINI_BASE_URL'}.get(provider))]
    for canonical, specific in aliases:
        for layer in reversed(layers):
            if any(name in layer and layer[name] is not None for name in (canonical, specific)):
                source.pop(specific, None)
                source[canonical] = layer.get(canonical) or layer.get(specific) or ''
                break
    return source


def initialize_user_config() -> bool:
    """Create an empty user configuration once, without touching existing settings."""
    path = FORGECODE_ENV_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not path.is_file():
            raise ConfigurationError('The user configuration path is not a file.')
        return False
    with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(USER_CONFIG_TEMPLATE)
    return True


def read_user_config() -> dict[str, str]:
    if not FORGECODE_ENV_PATH.is_file():
        return {}
    return {key: value for key, value in dotenv_values(FORGECODE_ENV_PATH, interpolate=False).items()
            if value is not None}


def save_user_config(updates: Mapping[str, str]) -> None:
    """Replace only requested model fields, preserving other entries and comments."""
    if not updates or not updates.keys() <= USER_MODEL_FIELDS:
        raise ConfigurationError('Unsupported user model setting.')
    if any(any(char in value for char in '\r\n\0') for value in updates.values()):
        raise ConfigurationError('Model settings must contain a single line without NUL characters.')
    path = FORGECODE_ENV_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = path.read_text(encoding='utf-8') if path.exists() else USER_CONFIG_TEMPLATE
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        for key, value in updates.items():
            set_key(temporary, key, value.replace('\\', '\\\\'), quote_mode='always', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class ForgeConfig:
    '''Validated configuration used to create the first model client.'''

    api_key: str = field(repr=False)
    model_id: str
    base_url: str | None = None
    max_tokens: int = DEFAULT_MODEL_MAX_TOKENS
    context_window: int | None = DEFAULT_MODEL_CONTEXT_WINDOW
    request_timeout_seconds: float = DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS
    provider: str = 'anthropic'
    reasoning_effort: str | None = None
    chat_token_field: str = 'max_completion_tokens'
    input_modalities: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.provider not in {'anthropic', 'openai_responses', 'openai_chat', 'deepseek', 'gemini'} and not self.base_url:
            raise ConfigurationError('Unknown providers require an explicit endpoint and a registered plugin')
        if self.chat_token_field not in {'max_tokens', 'max_completion_tokens'}:
            raise ConfigurationError('Invalid Chat Completions token field')
        if self.input_modalities is not None and (not isinstance(self.input_modalities, (list, tuple)) or
                not self.input_modalities or set(self.input_modalities) - {'text', 'image'}):
            raise ConfigurationError('Supported input modalities are text and image')
        api_key = self.api_key.strip()
        model_id = self.model_id.strip()
        default_url = {'anthropic': DEFAULT_ANTHROPIC_BASE_URL,
                       'openai_responses': 'https://api.openai.com/v1',
                       'deepseek': 'https://api.deepseek.com', 'openai_chat': 'https://api.openai.com/v1',
                       'gemini': 'https://generativelanguage.googleapis.com/v1beta'}.get(self.provider)
        base_url = (default_url if self.base_url is None else self.base_url).strip().rstrip('/')

        if not api_key:
            key_name = {'anthropic': 'ANTHROPIC_API_KEY', 'openai_responses': 'OPENAI_API_KEY',
                        'deepseek': 'DEEPSEEK_API_KEY', 'openai_chat': 'OPENAI_API_KEY',
                        'gemini': 'GEMINI_API_KEY'}.get(self.provider, 'FORGE_API_KEY')
            raise ConfigurationError(f'{key_name} is not set.')
        if not model_id:
            raise ConfigurationError('MODEL_ID is not set.')
        if not 1_024 <= self.max_tokens <= 65_536:
            raise ConfigurationError(
                'MODEL_MAX_TOKENS must be between 1024 and 65536.'
            )
        if self.context_window is not None:
            if not 4_096 <= self.context_window <= 2_000_000:
                raise ConfigurationError(
                    'MODEL_CONTEXT_WINDOW must be between 4096 and 2000000.'
                )
            if self.context_window <= self.max_tokens:
                raise ConfigurationError(
                    'MODEL_CONTEXT_WINDOW must be greater than '
                    'MODEL_MAX_TOKENS.'
                )
        if not 10 <= self.request_timeout_seconds <= 600:
            raise ConfigurationError(
                'MODEL_REQUEST_TIMEOUT_SECONDS must be between 10 and 600.'
            )

        parsed_url = urlsplit(base_url)
        if parsed_url.scheme not in {'http', 'https'} or not parsed_url.netloc:
            raise ConfigurationError(
                'ANTHROPIC_BASE_URL must be an absolute http(s) URL.'
            )

        object.__setattr__(self, 'api_key', api_key)
        object.__setattr__(self, 'model_id', model_id)
        object.__setattr__(self, 'base_url', base_url)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> ForgeConfig:
        '''Load settings from the environment or the nearest supported .env.'''
        if environ is None:
            project_env = Path.cwd() / '.env'
            source = model_environment(project_env)
            # Hooks/channels retain the existing project dotenv environment behavior.
            if project_env.is_file():
                load_dotenv(dotenv_path=project_env, override=False)
        else:
            source = environ

        raw_max_tokens = source.get(
            'MODEL_MAX_TOKENS',
            str(DEFAULT_MODEL_MAX_TOKENS),
        )
        try:
            max_tokens = int(raw_max_tokens)
        except ValueError as error:
            raise ConfigurationError(
                'MODEL_MAX_TOKENS must be an integer.'
            ) from error
        raw_context_window = source.get('MODEL_CONTEXT_WINDOW', '').strip()
        try:
            context_window = (
                int(raw_context_window) if raw_context_window else DEFAULT_MODEL_CONTEXT_WINDOW
            )
        except ValueError as error:
            raise ConfigurationError(
                'MODEL_CONTEXT_WINDOW must be an integer.'
            ) from error
        raw_request_timeout = source.get(
            'MODEL_REQUEST_TIMEOUT_SECONDS',
            str(DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS),
        )
        try:
            request_timeout_seconds = float(raw_request_timeout)
        except ValueError as error:
            raise ConfigurationError(
                'MODEL_REQUEST_TIMEOUT_SECONDS must be a number.'
            ) from error

        return cls(
            provider=(provider := source.get('FORGE_PROVIDER', 'anthropic')),
            api_key=source.get('FORGE_API_KEY') or source.get({
                'anthropic': 'ANTHROPIC_API_KEY', 'openai_responses': 'OPENAI_API_KEY',
                'deepseek': 'DEEPSEEK_API_KEY', 'openai_chat': 'OPENAI_API_KEY', 'gemini': 'GEMINI_API_KEY'}.get(provider, ''), ''),
            model_id=source.get('FORGE_MODEL') or source.get('MODEL_ID', ''),
            base_url=source.get('FORGE_BASE_URL') or source.get({
                'anthropic': 'ANTHROPIC_BASE_URL', 'openai_responses': 'OPENAI_BASE_URL',
                'deepseek': 'DEEPSEEK_BASE_URL', 'openai_chat': 'OPENAI_BASE_URL', 'gemini': 'GEMINI_BASE_URL'}.get(provider, ''), {
                'anthropic': DEFAULT_ANTHROPIC_BASE_URL, 'openai_responses': 'https://api.openai.com/v1',
                'deepseek': 'https://api.deepseek.com', 'openai_chat': 'https://api.openai.com/v1',
                'gemini': 'https://generativelanguage.googleapis.com/v1beta'}.get(provider, '')),
            reasoning_effort=source.get('FORGE_REASONING_EFFORT') or None,
            max_tokens=max_tokens,
            context_window=context_window,
            request_timeout_seconds=request_timeout_seconds,
        )


def warn_unknown_config_fields(path: Path, value: Mapping[str, object], supported: set[str]) -> None:
    """Keep legacy values intact and report only ignored field names."""
    unknown = sorted(set(value) - supported)
    if unknown:
        import warnings
        names = ', '.join(repr(name[:64]) for name in unknown[:16])
        warnings.warn(f'{path.name}: unsupported fields {names}; remove them or use supported fields '
                      f"{', '.join(sorted(supported))}. Values were ignored and the file was preserved.",
                      UserWarning, stacklevel=2)


@dataclass(frozen=True, slots=True)
class ModelSelection:
    provider: str
    model: str
    api_key_env: str | None = None
    base_url: str | None = None
    context_window: int | None = 262144
    max_tokens: int = 65536
    reasoning_effort: str | None = None
    chat_token_field: str = 'max_completion_tokens'
    input_modalities: tuple[str, ...] | None = None

    def __post_init__(self):
        if self.base_url:
            url = urlsplit(self.base_url)
            if url.username or url.password or url.query or url.fragment:
                raise ValueError('Model endpoint must not contain credentials, query or fragment')

    @property
    def credential_name(self):
        return self.api_key_env or {'anthropic': 'ANTHROPIC_API_KEY', 'openai_chat': 'OPENAI_API_KEY',
            'openai_responses': 'OPENAI_API_KEY', 'deepseek': 'DEEPSEEK_API_KEY', 'gemini': 'GEMINI_API_KEY'}.get(self.provider, 'FORGE_API_KEY')

    def resolve(self, environment, base=None):
        key = self.credential_name
        inherit = self.api_key_env is None and base and base.provider == self.provider and (
            self.base_url is None or self.base_url.rstrip('/') == base.base_url)
        secret = base.api_key if inherit else environment.get(key, '')
        return ForgeConfig(provider=self.provider, model_id=self.model, api_key=secret,
            base_url=self.base_url or (base.base_url if base and base.provider == self.provider else None),
            context_window=self.context_window, max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort, chat_token_field=self.chat_token_field,
            input_modalities=self.input_modalities)


def session_credentials(options):
    """Evaluation accepts only credential references from the explicit alias table."""
    if options.profile.name == 'evaluation':
        names = {ModelSelection(**row).credential_name for row in options.models.values()}
        return {name: os.environ[name] for name in names if name in os.environ}
    path = options.root / '.env' if options.root else None
    return model_environment(path, normalize_aliases=False)


def model_catalog(options):
    configured = {}
    if options.profile.name != 'evaluation':
        from forge.compositions import read_settings
        configured = read_settings().get('models', {})
    if not isinstance(configured, dict) or not isinstance(options.models, dict):
        raise ConfigurationError('Model aliases must be an object')
    result = {**configured, **options.models}
    if 'default' in result:
        raise ConfigurationError('default is reserved for the existing model configuration')
    return result


def restored_profile(conversation, state):
    """Recover a saved choice without mutating the active transport in place."""
    from dataclasses import replace
    if state.model_selection:
        selected = ModelSelection(**state.model_selection['selection']).resolve(
            conversation.model_environment, conversation.default_model_config)
        alias = state.model_selection['alias']
    else:
        selected = conversation.default_model_config
        alias = conversation.agent_definition.role_models.get('main') or 'default'
        if state.info.model:
            selected = replace(selected, model_id=state.info.model)
    if state.info.provider and state.info.provider != selected.provider:
        raise ConfigurationError('Stored provider differs from its model selection')
    return alias, selected


def config_for_alias(conversation, alias):
    if alias == 'default':
        return conversation.default_model_config, None
    if alias not in conversation.model_aliases:
        raise ConfigurationError(f'Unknown model alias: {alias}')
    selection = ModelSelection(**conversation.model_aliases[alias])
    options = getattr(conversation, 'session_options', None)
    inherit = options is None or options.profile.name != 'evaluation'
    return selection.resolve(conversation.model_environment, conversation.default_model_config if inherit else None), selection
