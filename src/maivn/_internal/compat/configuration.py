"""V1-compatible configuration objects backed by v2 ClientConfig.

Every field here reaches the client it configures. The models refuse unknown
fields, so a misspelt or removed setting fails instead of being ignored.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from maivn._internal.client import Client
from maivn._internal.config import DEFAULT_BASE_URL, DEFAULT_TOOL_EXECUTION_TIMEOUT, ClientConfig
from maivn._internal.removed_settings import (
    REMOVED_CLIENT_SETTINGS,
    refuse_removed_fields,
    refuse_removed_keywords,
)

if TYPE_CHECKING:
    from pathlib import Path

_NO_READER = 'nothing in the SDK read it; it has no replacement'
_REMOVED_SERVER_FIELDS = {
    'mock_base_url': f'{_NO_READER}; point base_url at the server you want',
    'max_retries': _NO_READER,
    'deployment_timezone': (
        'set the MAIVN_DEPLOYMENT_TIMEZONE environment variable, which the client sends'
    ),
}
_REMOVED_EXECUTION_FIELDS = {
    'default_timeout_seconds': 'use server.timeout_seconds for the HTTP timeout',
    'pending_event_timeout_seconds': _NO_READER,
    'max_parallel_tools': _NO_READER,
    'enable_background_execution': _NO_READER,
    'dependency_wait_timeout_seconds': REMOVED_CLIENT_SETTINGS['dependency_wait_timeout'],
    'total_execution_timeout_seconds': REMOVED_CLIENT_SETTINGS['total_execution_timeout'],
}
_REMOVED_SECTIONS = {
    'logging': (
        'no logging field was ever read; configure SDK logging with '
        'maivn.configure_logging() or the standard logging module'
    ),
}


class ServerConfiguration(BaseModel):
    """Server connection settings."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid')

    base_url: str = DEFAULT_BASE_URL
    timeout_seconds: float = 30.0
    project_id: str | None = None

    @model_validator(mode='before')
    @classmethod
    def _refuse_removed_settings(cls, data: object) -> object:
        return refuse_removed_fields('ServerConfiguration', _REMOVED_SERVER_FIELDS, data)


class ExecutionConfiguration(BaseModel):
    """SDK execution defaults."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid')

    tool_execution_timeout_seconds: float = Field(
        default=DEFAULT_TOOL_EXECUTION_TIMEOUT,
        gt=0,
        description=(
            'Seconds each SDK tool may run before the platform ends it with a timeout; '
            'at most 600 is sent.'
        ),
    )
    thread_id: str | None = None

    @model_validator(mode='before')
    @classmethod
    def _refuse_removed_settings(cls, data: object) -> object:
        return refuse_removed_fields('ExecutionConfiguration', _REMOVED_EXECUTION_FIELDS, data)


class SecurityConfiguration(BaseModel):
    """SDK security settings."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid', hide_input_in_errors=True)

    api_key: str | None = Field(default=None, repr=False)


class MaivnConfiguration(BaseModel):
    """V1-compatible nested SDK configuration."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid', hide_input_in_errors=True)

    server: ServerConfiguration = Field(default_factory=ServerConfiguration)
    execution: ExecutionConfiguration = Field(default_factory=ExecutionConfiguration)
    security: SecurityConfiguration = Field(default_factory=SecurityConfiguration)

    @model_validator(mode='before')
    @classmethod
    def _refuse_removed_settings(cls, data: object) -> object:
        return refuse_removed_fields('MaivnConfiguration', _REMOVED_SECTIONS, data)

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> MaivnConfiguration:
        """Build configuration from a raw mapping."""
        return cls.model_validate(value)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible mapping."""
        return cast('dict[str, object]', self.model_dump(mode='json', exclude_none=True))

    def to_client_config(self) -> ClientConfig:
        """Return the v2 client config represented by this configuration."""
        return ClientConfig.from_sources(
            api_key=self.security.api_key,
            project_id=self.server.project_id,
            base_url=self.server.base_url,
            timeout_seconds=self.server.timeout_seconds,
            thread_id=self.execution.thread_id,
            tool_execution_timeout=(
                self.execution.tool_execution_timeout_seconds
                if 'tool_execution_timeout_seconds' in self.execution.model_fields_set
                else None
            ),
        )


def _configuration_from_client_config(client_config: ClientConfig) -> MaivnConfiguration:
    """Represent every ClientConfig setting available through the nested compat model."""
    return MaivnConfiguration(
        server=ServerConfiguration(
            base_url=client_config.base_url_text,
            project_id=client_config.project_id,
            timeout_seconds=client_config.timeout_seconds,
        ),
        execution=ExecutionConfiguration(
            tool_execution_timeout_seconds=client_config.tool_execution_timeout,
            thread_id=client_config.thread_id,
        ),
        security=SecurityConfiguration(api_key=client_config.api_key),
    )


_configuration_var: ContextVar[MaivnConfiguration | None] = ContextVar(
    'maivn_configuration',
    default=None,
)


class ConfigurationBuilder:
    """Builder for creating MaivnConfiguration instances."""

    @staticmethod
    def from_dict(value: dict[str, object]) -> MaivnConfiguration:
        """Create configuration from a raw mapping."""
        return MaivnConfiguration.from_dict(value)

    @staticmethod
    @refuse_removed_keywords('ConfigurationBuilder.from_environment()', REMOVED_CLIENT_SETTINGS)
    def from_environment(  # noqa: PLR0913 - mirrors the supported ClientConfig input options.
        *,
        api_key: str | None = None,
        env_file: str | Path | None = None,
        api_key_file: str | Path | None = None,
        project_id: str | None = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        thread_id: str | None = None,
        tool_execution_timeout: float | None = None,
    ) -> MaivnConfiguration:
        """Create SDK configuration from explicit values over selected source files."""
        client_config = ClientConfig.from_sources(
            api_key=api_key,
            env_file=env_file,
            api_key_file=api_key_file,
            project_id=project_id,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            thread_id=thread_id,
            tool_execution_timeout=tool_execution_timeout,
        )
        return _configuration_from_client_config(client_config)


class ClientBuilder:
    """Factory helpers for creating v2 Client instances through v1 names."""

    @staticmethod
    def from_configuration(configuration: MaivnConfiguration) -> Client:
        """Create a v2 client from an explicit MaivnConfiguration instance."""
        return Client(config=configuration.to_client_config())

    @staticmethod
    @refuse_removed_keywords('ClientBuilder.from_environment()', REMOVED_CLIENT_SETTINGS)
    def from_environment(  # noqa: PLR0913 - mirrors the supported ClientConfig input options.
        *,
        api_key: str | None = None,
        env_file: str | Path | None = None,
        api_key_file: str | Path | None = None,
        project_id: str | None = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        thread_id: str | None = None,
        tool_execution_timeout: float | None = None,
    ) -> Client:
        """Create a client from explicit values over selected source files."""
        return Client(
            config=ClientConfig.from_sources(
                api_key=api_key,
                env_file=env_file,
                api_key_file=api_key_file,
                project_id=project_id,
                base_url=base_url,
                timeout_seconds=timeout_seconds,
                thread_id=thread_id,
                tool_execution_timeout=tool_execution_timeout,
            )
        )


def get_configuration() -> MaivnConfiguration:
    """Return the active configuration for this context."""
    config = _configuration_var.get()
    if config is None:
        config = MaivnConfiguration()
        _ = _configuration_var.set(config)
    return config


def set_configuration(config: MaivnConfiguration) -> None:
    """Set the active configuration for this context."""
    _ = _configuration_var.set(config)


__all__ = [
    'ClientBuilder',
    'ConfigurationBuilder',
    'ExecutionConfiguration',
    'MaivnConfiguration',
    'SecurityConfiguration',
    'ServerConfiguration',
    'get_configuration',
    'set_configuration',
]
