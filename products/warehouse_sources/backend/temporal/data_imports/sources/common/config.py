import json
import types
import typing
import reprlib
import builtins
import operator
import functools
import importlib
import dataclasses

from products.warehouse_sources.backend.facade.contracts import ConfigValueError, UndecryptedConfigError

META_KEY = "_SOURCE_CONFIG_META"

_T = typing.TypeVar("_T")

_SECRET_FIELD_NAME_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passphrase",
    "secret",
    "token",
    "key",
    "credential",
    "certificate",
    "root_ca",
    "connection_string",
    "authorization",
    "manifest_json",
)

REDACTED_VALUE_REPR = "'***'"


def _is_secret_field_name(name: str) -> bool:
    lowered = name.lower()
    return any(substring in lowered for substring in _SECRET_FIELD_NAME_SUBSTRINGS)


@reprlib.recursive_repr()
def _redacting_repr(self: typing.Any) -> str:
    """`__repr__` for config classes that redacts the values of secret-bearing fields.

    Nested config values render via their own (also redacting) repr, so secrets stay
    redacted at every level. A `None` value is shown as-is — there is nothing to leak and
    it usefully signals the secret is unset.
    """
    field_reprs = []
    for field in dataclasses.fields(self):
        if not field.repr:
            continue
        value = getattr(self, field.name)
        # A nested config (e.g. BigQuery's `key_file`) renders via its own redacting repr so
        # its non-secret fields stay visible; only a raw secret value is masked wholesale.
        if value is not None and _is_secret_field_name(field.name) and not is_config(value):
            field_reprs.append(f"{field.name}={REDACTED_VALUE_REPR}")
        else:
            field_reprs.append(f"{field.name}={value!r}")
    return f"{type(self).__name__}({', '.join(field_reprs)})"


class _Dataclass(typing.Protocol):
    __dataclass_fields__: typing.ClassVar[dict[str, typing.Any]]


class ConfigProtocol(_Dataclass, typing.Protocol):
    """Protocol for config dataclasses.

    Unfortunately, we cannot convince type checkers that the classes we decorate
    include additional synthesized methods (i.e. `from_dict`). So, if you use
    any of the methods, add this protocol to your config's parent classes as a
    way to tell type checkers everything is fine.

    Finally, a `ConfigProtocol` is also a dataclass, which is useful if you are going to
    keep passing this around.
    """

    @classmethod
    def from_dict(cls: type[_T], d: dict[str, typing.Any] | str) -> _T: ...

    @classmethod
    def validate_dict(cls: type[_T], d: dict[str, typing.Any]) -> tuple[bool, list[str]]: ...

    def to_dict(self) -> dict[str, typing.Any]: ...


@dataclasses.dataclass
class Config(ConfigProtocol):
    """
    Concrete protocol implementation for type checking.

    Examples:
        This works but mypy and other type checkers will complain:

        >>> @config
        ... class MyConfig: pass
        >>> MyConfig.from_dict({})
        MyConfig()

        Subclass from this class as an offering to the type gods:

        >>> @config
        ... class MyConfig(Config): pass
        >>> MyConfig.from_dict({})
        MyConfig()

        Obviously, you can also tell them to shut up with a type: ignore
        comment.
    """

    @classmethod
    def from_dict(cls: type[_T], d: dict[str, typing.Any] | str) -> _T:
        raise NotImplementedError

    @classmethod
    def validate_dict(cls: type[_T], d: dict[str, typing.Any]) -> tuple[bool, list[str]]:
        raise NotImplementedError

    def to_dict(self) -> dict[str, typing.Any]:
        return dataclasses.asdict(self)


def _noop_convert(x: typing.Any) -> typing.Any:
    """No-op function used as a default converter."""
    return x


# Fernet tokens always start with this marker (version byte 0x80 + timestamp, base64-encoded).
# A stored config value that still carries it never got decrypted upstream.
_ENCRYPTED_SECRET_PREFIX = "gAAAAA"


def _convert_value(
    convert: typing.Callable[[typing.Any], typing.Any], value: typing.Any, field_name: str
) -> typing.Any:
    if isinstance(value, str) and value.startswith(_ENCRYPTED_SECRET_PREFIX):
        raise UndecryptedConfigError(
            f"Config field '{field_name}' is still encrypted; the stored credentials could not be decrypted"
        )
    try:
        return convert(value)
    except (ValueError, TypeError) as e:
        raise ConfigValueError(f"Config field '{field_name}' has a value that could not be parsed") from e


@dataclasses.dataclass
class MetaConfig:
    """Class used to store metadata used for config."""

    prefix: str | None = None
    alias: str | None = None
    converter: typing.Callable[[typing.Any], typing.Any] = _noop_convert


def _selection_options(config_type: type) -> tuple[str, ...] | None:
    """The values a select container's `selection` field accepts, or None if it has no such field.

    A select field (e.g. Stripe `auth_method`) is a nested config whose branch is named by
    `selection`. Callers of the source API may send that branch as a bare string under the
    container name instead of a mapping, so both spellings must resolve to the same branch.
    """
    for field in dataclasses.fields(config_type):
        if field.name != "selection":
            continue
        field_type = _resolve_field_type(field, module_path=config_type.__module__)
        options = tuple(arg for arg in typing.get_args(field_type) if isinstance(arg, str))
        return options or None
    return None


_SWITCH_OFF_VALUES = frozenset({"false", "no", "0"})


def _is_disabled_switch_group(config_type: type, value: typing.Any) -> bool:
    """Whether `value` explicitly turns off a switch-group config (a nested config with `enabled`).

    The setup form sends a disabled group as `{"enabled": False, <inner fields>: ""}`, but API
    and MCP callers send only `{"enabled": False}` or a bare `False`. The inner fields are
    unused when the group is off, so they must not be reported as missing. Only the known
    "off" spellings count, so a malformed flag such as "on" still gets full validation.
    """
    if not any(f.name == "enabled" for f in dataclasses.fields(config_type)):
        return False
    flag = value.get("enabled") if isinstance(value, dict) else value
    if isinstance(flag, bool):
        return not flag
    return isinstance(flag, str) and flag.strip().lower() in _SWITCH_OFF_VALUES


def missing_field_error(field_name: str) -> str:
    """The error `validate_config` reports for a required field that is absent.

    Exposed so a source that replaces one of these with its own copy can match on it without
    duplicating the wording."""
    return f"Required field '{field_name}' is missing"


def validate_config(
    config_cls: type,
    d: dict[str, typing.Any],
    prefixes: tuple[str, ...] | None = None,
    *,
    require_fields: bool = True,
) -> tuple[bool, list[str]]:
    """
    Validate a dict against a config class.

    With `require_fields=False`, absent fields are not errors, but present values are still
    converted. A disabled switch group uses this, because `to_config` still converts its values.

    Returns:
        (is_valid, error_messages): Tuple of validation result and list of error messages
    """

    if not is_config(config_cls):
        return False, ["Class is not a valid config class"]

    errors = []
    top_level_prefixes = prefixes or ()

    fields = dataclasses.fields(config_cls)
    module_path = config_cls.__module__

    for field in fields:
        field_type = _resolve_field_type(field, module_path=module_path)
        field_meta: MetaConfig | None = field.metadata.get(META_KEY, None)

        field_flat_key = _get_flat_key(field, prefixes or (), d)
        field_nested_key = _get_nested_key(field, d)

        is_required = field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING

        if field_flat_key not in d and field_nested_key not in d and field.name not in d:
            # Field not found in dict
            if require_fields and is_required:
                errors.append(missing_field_error(field.name))
            continue

        is_nested_config = is_config(field_type) or _is_union_of_config(field_type)

        if (
            require_fields
            and is_required
            and not is_nested_config
            and not _accepts_none(field_type)
            and _lookup_present_value(d, field_flat_key, field_nested_key, field.name) is None
        ):
            # An explicit null for a required field (e.g. `host: null` from an API caller) would
            # otherwise pass and crash the credential check on the first string operation.
            errors.append(missing_field_error(field.name))
            continue

        # Validate nested configs
        if is_nested_config:
            if is_config(field_type):
                config_types = [field_type]
            else:
                config_types = [arg for arg in typing.get_args(field_type) if is_config(arg)]

            for config_type in config_types:
                group_disabled = field_nested_key in d and _is_disabled_switch_group(config_type, d[field_nested_key])
                if field_nested_key in d and isinstance(d[field_nested_key], dict):
                    is_valid, nested_errors = validate_config(
                        config_type,
                        d[field_nested_key],
                        prefixes,
                        require_fields=require_fields and not group_disabled,
                    )
                    if not is_valid:
                        errors.extend(nested_errors)
                else:
                    # A select container sent as a bare string names the branch to use, so an
                    # unknown value would otherwise pass validation and land on the default branch.
                    selection_options = _selection_options(config_type)
                    nested_value = d.get(field_nested_key)
                    if (
                        selection_options is not None
                        and isinstance(nested_value, str)
                        and nested_value not in selection_options
                    ):
                        errors.append(f"Field '{field.name}' must be one of: {', '.join(selection_options)}")
                        continue

                    # Trying a flat structure
                    field_type_meta = _try_get_meta(config_type)
                    if field_type_meta:
                        field_prefixes = _resolve_field_prefixes(
                            config_type, field_type_meta, field_meta, top_level_prefixes
                        )
                        is_valid, nested_errors = validate_config(
                            config_type, d, field_prefixes, require_fields=require_fields and not group_disabled
                        )
                        if not is_valid:
                            errors.extend(nested_errors)

        elif field_meta and field_meta.converter != _noop_convert:
            # Scalar field with a converter: presence is checked above, but a value that can't be
            # converted to the declared type (e.g. `port: "lakjsd"`) would otherwise slip through and
            # crash later in `to_config`. Run the converter now so it surfaces as a validation error.
            try:
                _convert_value(
                    field_meta.converter,
                    _lookup_present_value(d, field_flat_key, field_nested_key, field.name),
                    field.name,
                )
            except (ValueError, TypeError):
                errors.append(f"Field '{field.name}' has an invalid value")

    return len(errors) == 0, errors


def to_config(
    config_cls: type[ConfigProtocol],
    d: dict[str, typing.Any],
    prefixes: tuple[str, ...] | None = None,
    reserved_keys: frozenset[str] = frozenset(),
) -> ConfigProtocol:
    """Initialize a class from dict.

    This function recursively initializes any nested classes.

    Arguments:
        config_cls: The class we are initializing. Must be decorated with @config.
        d: The dictionary we are using to initialize the class.
        prefixes: Used in recursive call, should be left empty by top level
            callers.
        reserved_keys: Bare (unprefixed) key names that belong to a sibling field one level up
            and must not be read by this class's own fields. Used in recursive calls, should be
            left empty by top level callers. See its use below for why it exists.

    Raises:
        TypeError: If called with a class not decorated with @config.
    """
    if not is_config(config_cls):
        # Similar to exception raised by dataclass, but we raise our own
        # to indicate that you should use @config.
        raise TypeError("must be called with a config type or instance")

    top_level_prefixes = prefixes or ()
    inputs = {}

    fields = dataclasses.fields(config_cls)
    module_path = config_cls.__module__
    sibling_names = frozenset(f.name for f in fields)

    for field in fields:
        field_type = _resolve_field_type(field, module_path=module_path)
        field_meta: MetaConfig | None = field.metadata.get(META_KEY, None)

        field_flat_key = _get_flat_key(field, prefixes or (), d)
        field_nested_key = _get_nested_key(field, d)

        if field_flat_key in d:
            field_key = field_flat_key
        elif field_nested_key in d and field_nested_key not in reserved_keys:
            field_key = field_nested_key
        elif field.name not in reserved_keys:
            field_key = field.name
        else:
            # Every bare-name spelling of this key is reserved for a sibling field one level up
            # (see the call site below), so it must not be read here even though it is present in
            # `d`. `None` never collides with a real dict key, so the lookups below simply miss.
            field_key = None

        if field_meta and field_meta.converter != _noop_convert:
            convert = field_meta.converter
        else:
            convert = _noop_convert

        if is_config(field_type) or _is_union_of_config(field_type):
            # We are dealing with a nested config, which could be part of a union
            if is_config(field_type):
                config_types = typing.get_args(field.type) or (field_type,)
            else:
                config_types = typing.get_args(field_type)

            for config_type in config_types:
                if not is_config(config_type):
                    if config_type is type(None):
                        # The `None` arm of an `Optional[Config]` union must not claim the
                        # value meant for the config arm. When the config arm fails to parse
                        # a present mapping, falling through to here would assign the raw
                        # dict, leaving a typed field holding an untyped dict and crashing
                        # downstream (e.g. `config.ssh_tunnel.enabled`). Skip so the field
                        # falls back to its default instead.
                        continue
                    if field_key is None:
                        continue
                    try:
                        value = d[field_key]
                    except KeyError:
                        continue
                    else:
                        inputs[field.name] = _convert_value(convert, value, field.name)
                        break

                field_type_meta: MetaConfig | None = _try_get_meta(config_type)
                # We have checked that this is a config, so meta attribute must
                # be set
                assert field_type_meta

                if field_nested_key in d and isinstance(d[field_nested_key], dict):
                    # Only recurse into a nested config when the value is actually a
                    # mapping. A scalar under this key (e.g. a select field submitted
                    # flat as `auth_method: "oauth"` instead of nested) is not a nested
                    # config — fall through to the flat-structure path below. This mirrors
                    # the guard in `validate_config`; without it `validate_config` accepts
                    # the payload while `to_config` raises an unhandled `TypeError`.
                    try:
                        value = to_config(config_type, d[field_nested_key], prefixes)
                    except TypeError:
                        # We want to try all possible config types
                        continue
                    else:
                        inputs[field.name] = convert(value)
                        break

                else:
                    # Assuming a flat structure. The nested config is built from the very same
                    # mapping as its enclosing config, matched by bare (unprefixed) field name —
                    # see `_get_nested_key`. Left unchecked, that lets a nested config's field
                    # steal a sibling field's value purely by sharing its name (e.g. an SSH
                    # tunnel's own `host` reading the database's `host`). Reserve this config's
                    # other field names so the nested config can't read them by bare name; it can
                    # still be built from its own prefixed keys or its own defaults. Union with
                    # the reserved names inherited from callers above us, so a field several
                    # levels down (e.g. an SSH tunnel's `auth.password`) can't reach past its
                    # immediate parent and read a grandparent's bare key either (e.g. the
                    # database's own `password`, two levels up from `ssh_tunnel.auth`).
                    field_prefixes = _resolve_field_prefixes(
                        config_type, field_type_meta, field_meta, top_level_prefixes
                    )
                    child_reserved_keys = reserved_keys | (sibling_names - {field.name})

                    # A select container sent as a bare string (`auth_method: "oauth"`) names the
                    # branch the caller chose, so read it as `selection`. Without this the flat
                    # spelling silently falls back to the default branch.
                    flat_source = d
                    selection_options = _selection_options(config_type)
                    nested_value = d.get(field_nested_key)
                    if selection_options is not None and nested_value in selection_options:
                        flat_source = {**d, "selection": nested_value}

                    try:
                        value = to_config(config_type, flat_source, field_prefixes, reserved_keys=child_reserved_keys)
                    except TypeError:
                        # We want to try all possible config types
                        continue
                    else:
                        inputs[field.name] = convert(value)
                        break
        elif field_key is not None:
            try:
                value = d[field_key]
            except KeyError:
                continue
            else:
                inputs[field.name] = _convert_value(convert, value, field.name)

    try:
        return config_cls(**inputs)
    except TypeError as e:
        # Stored job inputs that don't supply a required (no-default) field make
        # `config_cls(**inputs)` raise the opaque builtin
        # `TypeError: X.__init__() missing 1 required positional argument: 'y'`, which is
        # impossible to triage from error tracking. Re-raise naming the missing field(s) — only
        # the field names, never their values, so no secret leaks. Kept a TypeError so the
        # union-config recursion above still catches it and tries the remaining arms.
        missing = [
            f.name
            for f in fields
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING and f.name not in inputs
        ]
        if not missing:
            raise
        raise TypeError(f"Cannot build '{config_cls.__name__}': missing required field(s) {missing}") from e


def _resolve_field_type(field: dataclasses.Field[typing.Any], module_path: str) -> type:
    """Resolve a field's type.

    If necessary, we resolve it by importing the module where the configuration
    is defined.
    """
    if isinstance(field.type, str):
        module = importlib.import_module(module_path)
        lookup_type = functools.partial(_lookup_str_type, module=module)

        if "|" in field.type:
            field_type = functools.reduce(operator.ior, map(lookup_type, field.type.split("|")))

        else:
            field_type = lookup_type(field.type)
    else:
        field_type = field.type

    return field_type


def _lookup_str_type(type_to_resolve: str, module) -> type:
    """Lookup a type in provided locals and globals.

    Used to resolve any type hints that are strings.
    """
    type_to_resolve = type_to_resolve.strip()

    if type_to_resolve == "None":
        return type(None)

    if hasattr(builtins, type_to_resolve) and isinstance(getattr(builtins, type_to_resolve), type):
        return getattr(builtins, type_to_resolve)

    try:
        return getattr(module, type_to_resolve)
    except AttributeError:
        try:
            return globals()[type_to_resolve]
        except KeyError:
            raise TypeError(f"Unknown type: '{type_to_resolve}'")


def _try_get_meta(t: type) -> MetaConfig | None:
    """Attempt to get metadata from config type."""
    try:
        field_type_meta: MetaConfig | None = t.__source_config_meta  # type: ignore
    except AttributeError:
        field_type_meta = None
    return field_type_meta


def _lookup_present_value(d: dict[str, typing.Any], flat_key: str, nested_key: str, name: str) -> typing.Any:
    if flat_key in d:
        return d[flat_key]
    if nested_key in d:
        return d[nested_key]
    return d[name]


def _accepts_none(t: typing.Any) -> bool:
    if t is typing.Any or t is type(None):
        return True
    origin = typing.get_origin(t)
    return (origin is typing.Union or origin is types.UnionType) and type(None) in typing.get_args(t)


def _is_union_of_config(t: typing.Any) -> bool:
    """Check if given type is a union consisting of at least one config."""
    origin = typing.get_origin(t)
    return (origin is typing.Union or origin is types.UnionType) and any(is_config(arg) for arg in typing.get_args(t))


def is_config(maybe_config: typing.Any):
    """Check meta attribute to identify config classes."""
    return hasattr(maybe_config, "__source_config_meta")


def _resolve_field_prefixes(
    t: type, cls_meta: MetaConfig, field_meta: MetaConfig | None, top_level_prefixes: tuple[str, ...]
):
    """Resolve a prefix to use when field is stored in flat dictionary."""
    field_prefix = cls_meta.prefix

    if field_meta and field_meta.prefix is not None:
        # Prefer attribute-level prefix if set
        field_prefixes = (*top_level_prefixes, field_meta.prefix)
    elif field_prefix:
        # Prefer the class-level prefix if set
        field_prefixes = (*top_level_prefixes, field_prefix)
    else:
        default_field_prefix = _get_default_prefix_for_class(t)
        field_prefixes = (*top_level_prefixes, default_field_prefix)

    return field_prefixes


def _get_flat_key(field: dataclasses.Field[typing.Any], prefixes: tuple[str, ...], d: dict[str, typing.Any]) -> str:
    """Get the key used to lookup a field in a flat dictionary."""
    try:
        config_meta = field.metadata[META_KEY]
    except KeyError:
        return "_".join((*prefixes, field.name))

    name = field.name
    if config_meta.alias is not None:
        if config_meta.alias in d.keys():
            name = config_meta.alias
        elif field.name in d.keys():
            pass
        else:
            name = config_meta.alias

    if config_meta.prefix is not None:
        prefixes = (config_meta.prefix,)

    return "_".join((*prefixes, name))


def _get_nested_key(field: dataclasses.Field[typing.Any], d: dict[str, typing.Any]) -> str:
    """Get the key used to lookup a field in a nested dictionary."""
    name = field.name

    try:
        config_meta = field.metadata[META_KEY]
    except KeyError:
        return name

    if config_meta.alias is not None:
        if config_meta.alias in d.keys():
            name = config_meta.alias
        elif field.name in d.keys():
            pass
        else:
            name = config_meta.alias

    return name


def _get_default_prefix_for_class(cls: type) -> str:
    """Get a default prefix for given class based on name.

    This function attempts to extract words from a class name to form a string
    with words separated by '_'.

    In this context, word has multiple exclusive definitions:
    * An uppercase character followed by a sequence of lowercase characters.
    * A sequence of uppercase characters.

    Moreover, continuing with the heuristics, we exclude the string
    "config" from the default prefix if it's the final component, unless it is
    the only string in the class name.

    These are only heuristics though and there are cases in which we cannot
    separate words, like if a class name is composed of multiple continuous
    uppercase characters, e.g. "AWSKMSKey" would result in "awskms_key" instead
    of perhaps the expected "aws_kms_key".

    Examples:
        >>> class SSHTunnel: ...
        >>> _get_default_prefix_for_class(SSHTunnel)
        'ssh_tunnel'
        >>> class SSHTunnelConfig: ...
        >>> _get_default_prefix_for_class(SSHTunnelConfig)
        'ssh_tunnel'
        >>> class Test: ...
        >>> _get_default_prefix_for_class(Test)
        'test'
        >>> class MyClass: ...
        >>> _get_default_prefix_for_class(MyClass)
        'my_class'
        >>> class AWSKMSKey: ...
        >>> _get_default_prefix_for_class(AWSKMSKey)
        'awskms_key'
        >>> class Config: ...
        >>> _get_default_prefix_for_class(Config)
        'config'
    """
    cls_name = cls.__name__
    split = []
    current = ""

    for index, c in enumerate(cls_name):
        current += c.lower()

        try:
            next = cls_name[index + 1]
        except IndexError:
            split.append(current)
        else:
            if next.isupper() and c.islower():
                # Going from lower to upper indicates new word starts with next char
                # and we should flush the current word.
                split.append(current)
                current = ""
            elif next.islower() and cls_name[: index + 1].isupper() and len(current) > 1:
                # We just finished with a sequence of uppercase characters and
                # we assume the last one we added was the start of the next word.
                split.append(current[:-1])
                current = current[-1]

    if len(split) > 1 and split[-1] == "config":
        split = split[:-1]

    return "_".join(split)


def value(
    *,
    default: _T | None = None,
    default_factory: typing.Callable[[], _T] | None = None,
    init: bool = True,
    repr: bool = True,
    hash: bool | None = None,
    compare: bool = True,
    kw_only: bool = False,
    prefix: str | None = None,
    alias: str | None = None,
    converter: typing.Callable[[typing.Any], typing.Any] = _noop_convert,
) -> _T:
    """Wrapper for config values to enable additional functionality.

    Usage is similar to `dataclasses.field` and all its arguments are supported,
    except for `metadata` which we manage here to enable additional
    functionality.

    Following arguments description will omit arguments that are simply passed
    along to `dataclasses.field`

    Arguments:
        prefix: Define a new prefix to lookup this value in a mapping.
        alias: Set a new lookup alias for this value in a mapping.
        converter: A function to convert the value obtained from the mapping.
    """
    metadata = {META_KEY: MetaConfig(prefix=prefix, alias=alias, converter=converter)}

    if default is not None:
        return dataclasses.field(
            default=default,
            hash=hash,
            compare=compare,
            init=init,
            repr=repr,
            kw_only=kw_only,
            metadata=metadata,
        )
    elif default_factory:
        return dataclasses.field(
            default_factory=default_factory,
            hash=hash,
            compare=compare,
            init=init,
            repr=repr,
            kw_only=kw_only,
            metadata=metadata,
        )
    else:
        return dataclasses.field(
            hash=hash,
            compare=compare,
            init=init,
            repr=repr,
            kw_only=kw_only,
            metadata=metadata,
        )


@typing.overload
@typing.dataclass_transform()
def config(maybe_cls: None = ..., *, prefix: str | None = None) -> typing.Callable[[type[_T]], type[_T]]: ...


@typing.overload
@typing.dataclass_transform()
def config(maybe_cls: type[_T], *, prefix: str | None = None) -> type[_T]: ...


def config(
    maybe_cls: type[_T] | None = None, *, prefix: str | None = None
) -> type[_T] | typing.Callable[[type[_T]], type[_T]]:
    """Wrap a class to mark it as a config.

    A config class will include a `from_dict` `classmethod` to initialize
    the config from a dictionary.

    Arguments:
        prefix: Optionally override the default prefix for this class.
    """

    def wrap(cls: type[_T]) -> type[_T]:
        def from_dict(cls, d: dict[str, typing.Any] | str):
            if isinstance(d, str):
                # Stored config (an `EncryptedJSONField`) can come back double-encoded: a JSON
                # string holding the mapping rather than the mapping itself. Recover by decoding
                # it once so the sync proceeds instead of crashing.
                try:
                    d = json.loads(d)
                except json.JSONDecodeError:
                    pass

            if not isinstance(d, dict):
                # Anything still not a mapping (a non-object JSON value, bytes, ...) can't build a
                # config. Fail with an actionable message instead of the opaque
                # `TypeError: string indices must be integers` raised when `to_config` indexes it.
                raise TypeError(f"Cannot build '{cls.__name__}' from {type(d).__name__}; expected a mapping")

            if prefix:
                prefixes = (prefix,)
            else:
                prefixes = None

            return to_config(cls, d, prefixes=prefixes)

        def validate_dict(cls, d: dict[str, typing.Any]):
            if prefix:
                prefixes = (prefix,)
            else:
                prefixes = None

            return validate_config(cls, d, prefixes=prefixes)

        try:
            delattr(cls, "__dataclass_fields__")
        except AttributeError:
            pass

        cls = dataclasses.dataclass(cls)
        setattr(cls, "from_dict", classmethod(from_dict))  # noqa: B010
        setattr(cls, "validate_dict", classmethod(validate_dict))  # noqa: B010
        setattr(cls, "__source_config_meta", MetaConfig(prefix=prefix))  # noqa: B010
        # Override the dataclass-generated repr so credentials never reach logs or
        # error-tracking stack-frame locals.
        cls.__repr__ = _redacting_repr  # type: ignore[method-assign]

        return cls

    if maybe_cls is not None:
        return wrap(maybe_cls)

    return wrap


def str_to_bool(s: str | bool) -> bool:
    """A converter to return a bool from a str."""
    if isinstance(s, bool):
        return s
    if not isinstance(s, str):
        raise TypeError(f"expected a string or bool, got {type(s).__name__}")

    return s.lower() in {"true", "yes", "1"}


def str_to_int(s: str | int) -> int:
    """A converter to return a str to an int."""

    if isinstance(s, int):
        return s
    else:
        return int(s)


def str_to_optional_int(s: str | int | float | None) -> int | None:
    """A converter to return a str to optional int."""
    if s is None:
        return None
    elif isinstance(s, int | float):
        # Covers ints, bools, and floats (e.g. numeric JSON values from the frontend).
        return int(s)
    elif not isinstance(s, str):
        raise TypeError(f"expected a string, number, or None, got {type(s).__name__}")
    elif s.strip() == "":
        return None
    else:
        return int(s)


def str_to_optional_list(s: str | list[typing.Any] | None) -> list[str] | None:
    """A converter to return an optional list of strings from a list, a JSON-array string,
    or a comma-separated string. Empty inputs normalize to None."""
    if s is None:
        return None
    if isinstance(s, list):
        values = [str(item).strip() for item in s]
    elif isinstance(s, str):
        stripped = s.strip()
        if stripped == "":
            return None
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                values = [str(item).strip() for item in parsed]
            else:
                values = [stripped]
        else:
            values = [item.strip() for item in stripped.split(",")]
    else:
        # A non-str/list value (e.g. a dict submitted for a multi-select field) has no list
        # interpretation. Raise so `_convert_value` surfaces it as a clean validation error
        # instead of an unhandled `AttributeError` from calling `.strip()` on it.
        raise TypeError(f"expected a string, list, or None, got {type(s).__name__}")
    values = [value for value in values if value]
    return values or None
