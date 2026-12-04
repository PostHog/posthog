from collections.abc import (
    Iterable as _Iterable,
    Mapping as _Mapping,
)
from typing import (
    ClassVar as _ClassVar,
    Optional as _Optional,
    Union as _Union,
)

from google.protobuf import (
    descriptor as _descriptor,
    message as _message,
)
from google.protobuf.internal import (
    containers as _containers,
    enum_type_wrapper as _enum_type_wrapper,
)

from personhog.types.v1 import common_pb2 as _common_pb2

DESCRIPTOR: _descriptor.FileDescriptor

class DeletePersonsMode(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DELETE_PERSONS_MODE_UNSPECIFIED: _ClassVar[DeletePersonsMode]
    DELETE_PERSONS_MODE_HARD: _ClassVar[DeletePersonsMode]
    DELETE_PERSONS_MODE_TOMBSTONE: _ClassVar[DeletePersonsMode]

class VersionFloorOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    VERSION_FLOOR_OUTCOME_UNSPECIFIED: _ClassVar[VersionFloorOutcome]
    VERSION_FLOOR_OUTCOME_TOMBSTONE_INSERTED: _ClassVar[VersionFloorOutcome]
    VERSION_FLOOR_OUTCOME_TOMBSTONE_RAISED: _ClassVar[VersionFloorOutcome]
    VERSION_FLOOR_OUTCOME_TOMBSTONE_AT_FLOOR: _ClassVar[VersionFloorOutcome]
    VERSION_FLOOR_OUTCOME_LIVE: _ClassVar[VersionFloorOutcome]

class LifecycleOpType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    LIFECYCLE_OP_TYPE_UNSPECIFIED: _ClassVar[LifecycleOpType]
    LIFECYCLE_OP_TYPE_DELETE: _ClassVar[LifecycleOpType]
    LIFECYCLE_OP_TYPE_MERGE: _ClassVar[LifecycleOpType]

class ReleaseOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RELEASE_OUTCOME_UNSPECIFIED: _ClassVar[ReleaseOutcome]
    RELEASE_OUTCOME_COMMITTED: _ClassVar[ReleaseOutcome]
    RELEASE_OUTCOME_ABORTED: _ClassVar[ReleaseOutcome]

class RaiseOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RAISE_OUTCOME_UNSPECIFIED: _ClassVar[RaiseOutcome]
    RAISE_OUTCOME_RAISED: _ClassVar[RaiseOutcome]
    RAISE_OUTCOME_AT_OR_ABOVE: _ClassVar[RaiseOutcome]
    RAISE_OUTCOME_NOT_LIVE: _ClassVar[RaiseOutcome]
    RAISE_OUTCOME_MISSING: _ClassVar[RaiseOutcome]

class RestoreOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_OUTCOME_UNSPECIFIED: _ClassVar[RestoreOutcome]
    RESTORE_OUTCOME_INSERTED: _ClassVar[RestoreOutcome]
    RESTORE_OUTCOME_EXISTS_LIVE: _ClassVar[RestoreOutcome]
    RESTORE_OUTCOME_EXISTS_TOMBSTONED: _ClassVar[RestoreOutcome]
    RESTORE_OUTCOME_NO_DISTINCT_ID: _ClassVar[RestoreOutcome]

class DistinctIdWriteAction(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DISTINCT_ID_WRITE_ACTION_UNSPECIFIED: _ClassVar[DistinctIdWriteAction]
    DISTINCT_ID_WRITE_ACTION_INSERT: _ClassVar[DistinctIdWriteAction]
    DISTINCT_ID_WRITE_ACTION_RAISE: _ClassVar[DistinctIdWriteAction]
    DISTINCT_ID_WRITE_ACTION_TOMBSTONE: _ClassVar[DistinctIdWriteAction]

class DistinctIdWriteOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DISTINCT_ID_WRITE_OUTCOME_UNSPECIFIED: _ClassVar[DistinctIdWriteOutcome]
    DISTINCT_ID_WRITE_OUTCOME_APPLIED: _ClassVar[DistinctIdWriteOutcome]
    DISTINCT_ID_WRITE_OUTCOME_UNCHANGED: _ClassVar[DistinctIdWriteOutcome]
    DISTINCT_ID_WRITE_OUTCOME_PRECONDITION_FAILED: _ClassVar[DistinctIdWriteOutcome]
    DISTINCT_ID_WRITE_OUTCOME_PERSON_NOT_LIVE: _ClassVar[DistinctIdWriteOutcome]

DELETE_PERSONS_MODE_UNSPECIFIED: DeletePersonsMode
DELETE_PERSONS_MODE_HARD: DeletePersonsMode
DELETE_PERSONS_MODE_TOMBSTONE: DeletePersonsMode
VERSION_FLOOR_OUTCOME_UNSPECIFIED: VersionFloorOutcome
VERSION_FLOOR_OUTCOME_TOMBSTONE_INSERTED: VersionFloorOutcome
VERSION_FLOOR_OUTCOME_TOMBSTONE_RAISED: VersionFloorOutcome
VERSION_FLOOR_OUTCOME_TOMBSTONE_AT_FLOOR: VersionFloorOutcome
VERSION_FLOOR_OUTCOME_LIVE: VersionFloorOutcome
LIFECYCLE_OP_TYPE_UNSPECIFIED: LifecycleOpType
LIFECYCLE_OP_TYPE_DELETE: LifecycleOpType
LIFECYCLE_OP_TYPE_MERGE: LifecycleOpType
RELEASE_OUTCOME_UNSPECIFIED: ReleaseOutcome
RELEASE_OUTCOME_COMMITTED: ReleaseOutcome
RELEASE_OUTCOME_ABORTED: ReleaseOutcome
RAISE_OUTCOME_UNSPECIFIED: RaiseOutcome
RAISE_OUTCOME_RAISED: RaiseOutcome
RAISE_OUTCOME_AT_OR_ABOVE: RaiseOutcome
RAISE_OUTCOME_NOT_LIVE: RaiseOutcome
RAISE_OUTCOME_MISSING: RaiseOutcome
RESTORE_OUTCOME_UNSPECIFIED: RestoreOutcome
RESTORE_OUTCOME_INSERTED: RestoreOutcome
RESTORE_OUTCOME_EXISTS_LIVE: RestoreOutcome
RESTORE_OUTCOME_EXISTS_TOMBSTONED: RestoreOutcome
RESTORE_OUTCOME_NO_DISTINCT_ID: RestoreOutcome
DISTINCT_ID_WRITE_ACTION_UNSPECIFIED: DistinctIdWriteAction
DISTINCT_ID_WRITE_ACTION_INSERT: DistinctIdWriteAction
DISTINCT_ID_WRITE_ACTION_RAISE: DistinctIdWriteAction
DISTINCT_ID_WRITE_ACTION_TOMBSTONE: DistinctIdWriteAction
DISTINCT_ID_WRITE_OUTCOME_UNSPECIFIED: DistinctIdWriteOutcome
DISTINCT_ID_WRITE_OUTCOME_APPLIED: DistinctIdWriteOutcome
DISTINCT_ID_WRITE_OUTCOME_UNCHANGED: DistinctIdWriteOutcome
DISTINCT_ID_WRITE_OUTCOME_PRECONDITION_FAILED: DistinctIdWriteOutcome
DISTINCT_ID_WRITE_OUTCOME_PERSON_NOT_LIVE: DistinctIdWriteOutcome

class Person(_message.Message):
    __slots__ = (
        "id",
        "uuid",
        "team_id",
        "properties",
        "created_at",
        "version",
        "is_identified",
        "is_user_id",
        "last_seen_at",
        "is_deleted",
    )
    ID_FIELD_NUMBER: _ClassVar[int]
    UUID_FIELD_NUMBER: _ClassVar[int]
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    IS_IDENTIFIED_FIELD_NUMBER: _ClassVar[int]
    IS_USER_ID_FIELD_NUMBER: _ClassVar[int]
    LAST_SEEN_AT_FIELD_NUMBER: _ClassVar[int]
    IS_DELETED_FIELD_NUMBER: _ClassVar[int]
    id: int
    uuid: str
    team_id: int
    properties: bytes
    created_at: int
    version: int
    is_identified: bool
    is_user_id: bool
    last_seen_at: int
    is_deleted: bool
    def __init__(
        self,
        id: _Optional[int] = ...,
        uuid: _Optional[str] = ...,
        team_id: _Optional[int] = ...,
        properties: _Optional[bytes] = ...,
        created_at: _Optional[int] = ...,
        version: _Optional[int] = ...,
        is_identified: bool = ...,
        is_user_id: bool = ...,
        last_seen_at: _Optional[int] = ...,
        is_deleted: bool = ...,
    ) -> None: ...

class DistinctIdWithVersion(_message.Message):
    __slots__ = ("distinct_id", "version", "id")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    version: int
    id: int
    def __init__(
        self, distinct_id: _Optional[str] = ..., version: _Optional[int] = ..., id: _Optional[int] = ...
    ) -> None: ...

class PersonWithDistinctIds(_message.Message):
    __slots__ = ("distinct_id", "person")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    person: Person
    def __init__(
        self, distinct_id: _Optional[str] = ..., person: _Optional[_Union[Person, _Mapping]] = ...
    ) -> None: ...

class PersonDistinctIds(_message.Message):
    __slots__ = ("person_id", "distinct_ids")
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    person_id: int
    distinct_ids: _containers.RepeatedCompositeFieldContainer[DistinctIdWithVersion]
    def __init__(
        self,
        person_id: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[_Union[DistinctIdWithVersion, _Mapping]]] = ...,
    ) -> None: ...

class PersonWithTeamDistinctId(_message.Message):
    __slots__ = ("key", "person")
    KEY_FIELD_NUMBER: _ClassVar[int]
    PERSON_FIELD_NUMBER: _ClassVar[int]
    key: _common_pb2.TeamDistinctId
    person: Person
    def __init__(
        self,
        key: _Optional[_Union[_common_pb2.TeamDistinctId, _Mapping]] = ...,
        person: _Optional[_Union[Person, _Mapping]] = ...,
    ) -> None: ...

class GetPersonRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class GetPersonResponse(_message.Message):
    __slots__ = ("person",)
    PERSON_FIELD_NUMBER: _ClassVar[int]
    person: Person
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ...) -> None: ...

class GetPersonsRequest(_message.Message):
    __slots__ = ("team_id", "person_ids", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_ids: _containers.RepeatedScalarFieldContainer[int]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_ids: _Optional[_Iterable[int]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class PersonsResponse(_message.Message):
    __slots__ = ("persons", "missing_ids")
    PERSONS_FIELD_NUMBER: _ClassVar[int]
    MISSING_IDS_FIELD_NUMBER: _ClassVar[int]
    persons: _containers.RepeatedCompositeFieldContainer[Person]
    missing_ids: _containers.RepeatedScalarFieldContainer[int]
    def __init__(
        self,
        persons: _Optional[_Iterable[_Union[Person, _Mapping]]] = ...,
        missing_ids: _Optional[_Iterable[int]] = ...,
    ) -> None: ...

class GetPersonByUuidRequest(_message.Message):
    __slots__ = ("team_id", "uuid", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    UUID_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    uuid: str
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        uuid: _Optional[str] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class GetPersonsByUuidsRequest(_message.Message):
    __slots__ = ("team_id", "uuids", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    UUIDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    uuids: _containers.RepeatedScalarFieldContainer[str]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        uuids: _Optional[_Iterable[str]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class GetPersonByDistinctIdRequest(_message.Message):
    __slots__ = ("team_id", "distinct_id", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    distinct_id: str
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        distinct_id: _Optional[str] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class GetPersonsByDistinctIdsInTeamRequest(_message.Message):
    __slots__ = ("team_id", "distinct_ids", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    distinct_ids: _containers.RepeatedScalarFieldContainer[str]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[str]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class PersonsByDistinctIdsInTeamResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[PersonWithDistinctIds]
    def __init__(self, results: _Optional[_Iterable[_Union[PersonWithDistinctIds, _Mapping]]] = ...) -> None: ...

class GetPersonsByDistinctIdsRequest(_message.Message):
    __slots__ = ("team_distinct_ids", "read_options")
    TEAM_DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_distinct_ids: _containers.RepeatedCompositeFieldContainer[_common_pb2.TeamDistinctId]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_distinct_ids: _Optional[_Iterable[_Union[_common_pb2.TeamDistinctId, _Mapping]]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class PersonsByDistinctIdsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[PersonWithTeamDistinctId]
    def __init__(self, results: _Optional[_Iterable[_Union[PersonWithTeamDistinctId, _Mapping]]] = ...) -> None: ...

class GetDistinctIdsForPersonRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "read_options", "limit", "cursor_id")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    CURSOR_ID_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    read_options: _common_pb2.ReadOptions
    limit: int
    cursor_id: int
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
        limit: _Optional[int] = ...,
        cursor_id: _Optional[int] = ...,
    ) -> None: ...

class GetDistinctIdsForPersonResponse(_message.Message):
    __slots__ = ("distinct_ids", "next_cursor_id")
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    NEXT_CURSOR_ID_FIELD_NUMBER: _ClassVar[int]
    distinct_ids: _containers.RepeatedCompositeFieldContainer[DistinctIdWithVersion]
    next_cursor_id: int
    def __init__(
        self,
        distinct_ids: _Optional[_Iterable[_Union[DistinctIdWithVersion, _Mapping]]] = ...,
        next_cursor_id: _Optional[int] = ...,
    ) -> None: ...

class GetDistinctIdsForPersonsRequest(_message.Message):
    __slots__ = ("team_id", "person_ids", "read_options", "limit_per_person")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    LIMIT_PER_PERSON_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_ids: _containers.RepeatedScalarFieldContainer[int]
    read_options: _common_pb2.ReadOptions
    limit_per_person: int
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_ids: _Optional[_Iterable[int]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
        limit_per_person: _Optional[int] = ...,
    ) -> None: ...

class GetDistinctIdsForPersonsResponse(_message.Message):
    __slots__ = ("person_distinct_ids",)
    PERSON_DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    person_distinct_ids: _containers.RepeatedCompositeFieldContainer[PersonDistinctIds]
    def __init__(
        self, person_distinct_ids: _Optional[_Iterable[_Union[PersonDistinctIds, _Mapping]]] = ...
    ) -> None: ...

class UpdatePersonPropertiesRequest(_message.Message):
    __slots__ = (
        "team_id",
        "person_id",
        "event_name",
        "set_properties",
        "set_once_properties",
        "unset_properties",
        "is_identified",
        "last_seen_at",
        "force_update",
    )
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    EVENT_NAME_FIELD_NUMBER: _ClassVar[int]
    SET_PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    SET_ONCE_PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    UNSET_PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    IS_IDENTIFIED_FIELD_NUMBER: _ClassVar[int]
    LAST_SEEN_AT_FIELD_NUMBER: _ClassVar[int]
    FORCE_UPDATE_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    event_name: str
    set_properties: bytes
    set_once_properties: bytes
    unset_properties: _containers.RepeatedScalarFieldContainer[str]
    is_identified: bool
    last_seen_at: int
    force_update: bool
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        event_name: _Optional[str] = ...,
        set_properties: _Optional[bytes] = ...,
        set_once_properties: _Optional[bytes] = ...,
        unset_properties: _Optional[_Iterable[str]] = ...,
        is_identified: bool = ...,
        last_seen_at: _Optional[int] = ...,
        force_update: bool = ...,
    ) -> None: ...

class UpdatePersonPropertiesResponse(_message.Message):
    __slots__ = ("person", "updated")
    PERSON_FIELD_NUMBER: _ClassVar[int]
    UPDATED_FIELD_NUMBER: _ClassVar[int]
    person: Person
    updated: bool
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ..., updated: bool = ...) -> None: ...

class RaisePersonVersionRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "min_version")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    MIN_VERSION_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    min_version: int
    def __init__(
        self, team_id: _Optional[int] = ..., person_id: _Optional[int] = ..., min_version: _Optional[int] = ...
    ) -> None: ...

class RaisePersonVersionResponse(_message.Message):
    __slots__ = ("person", "raised")
    PERSON_FIELD_NUMBER: _ClassVar[int]
    RAISED_FIELD_NUMBER: _ClassVar[int]
    person: Person
    raised: bool
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ..., raised: bool = ...) -> None: ...

class DeletePersonsRequest(_message.Message):
    __slots__ = ("team_id", "person_uuids", "mode")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUIDS_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_uuids: _containers.RepeatedScalarFieldContainer[str]
    mode: DeletePersonsMode
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_uuids: _Optional[_Iterable[str]] = ...,
        mode: _Optional[_Union[DeletePersonsMode, str]] = ...,
    ) -> None: ...

class TombstonedDistinctId(_message.Message):
    __slots__ = ("distinct_id", "version")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    version: int
    def __init__(self, distinct_id: _Optional[str] = ..., version: _Optional[int] = ...) -> None: ...

class TombstonedPerson(_message.Message):
    __slots__ = ("person_uuid", "version", "distinct_ids")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    version: int
    distinct_ids: _containers.RepeatedCompositeFieldContainer[TombstonedDistinctId]
    def __init__(
        self,
        person_uuid: _Optional[str] = ...,
        version: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[_Union[TombstonedDistinctId, _Mapping]]] = ...,
    ) -> None: ...

class DeletePersonsResponse(_message.Message):
    __slots__ = ("deleted_count", "tombstoned", "tombstones")
    DELETED_COUNT_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONED_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONES_FIELD_NUMBER: _ClassVar[int]
    deleted_count: int
    tombstoned: bool
    tombstones: _containers.RepeatedCompositeFieldContainer[TombstonedPerson]
    def __init__(
        self,
        deleted_count: _Optional[int] = ...,
        tombstoned: bool = ...,
        tombstones: _Optional[_Iterable[_Union[TombstonedPerson, _Mapping]]] = ...,
    ) -> None: ...

class GetPersonTombstonesRequest(_message.Message):
    __slots__ = ("team_id", "person_uuids")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUIDS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_uuids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, team_id: _Optional[int] = ..., person_uuids: _Optional[_Iterable[str]] = ...) -> None: ...

class GetPersonTombstonesResponse(_message.Message):
    __slots__ = ("tombstones",)
    TOMBSTONES_FIELD_NUMBER: _ClassVar[int]
    tombstones: _containers.RepeatedCompositeFieldContainer[TombstonedPerson]
    def __init__(self, tombstones: _Optional[_Iterable[_Union[TombstonedPerson, _Mapping]]] = ...) -> None: ...

class AckedPersonTombstone(_message.Message):
    __slots__ = ("person_uuid", "version")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    version: int
    def __init__(self, person_uuid: _Optional[str] = ..., version: _Optional[int] = ...) -> None: ...

class AckPersonTombstonesRequest(_message.Message):
    __slots__ = ("team_id", "tombstones")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONES_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    tombstones: _containers.RepeatedCompositeFieldContainer[AckedPersonTombstone]
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        tombstones: _Optional[_Iterable[_Union[AckedPersonTombstone, _Mapping]]] = ...,
    ) -> None: ...

class AckPersonTombstonesResponse(_message.Message):
    __slots__ = ("cleared_count",)
    CLEARED_COUNT_FIELD_NUMBER: _ClassVar[int]
    cleared_count: int
    def __init__(self, cleared_count: _Optional[int] = ...) -> None: ...

class ListPersonTombstoneQueueRequest(_message.Message):
    __slots__ = ("after_team_id", "after_person_uuid", "limit", "team_id")
    AFTER_TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    AFTER_PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    after_team_id: int
    after_person_uuid: str
    limit: int
    team_id: int
    def __init__(
        self,
        after_team_id: _Optional[int] = ...,
        after_person_uuid: _Optional[str] = ...,
        limit: _Optional[int] = ...,
        team_id: _Optional[int] = ...,
    ) -> None: ...

class PersonTombstoneQueueEntry(_message.Message):
    __slots__ = ("team_id", "person_uuid", "person_version", "tombstoned_at")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    PERSON_VERSION_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONED_AT_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_uuid: str
    person_version: int
    tombstoned_at: int
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_uuid: _Optional[str] = ...,
        person_version: _Optional[int] = ...,
        tombstoned_at: _Optional[int] = ...,
    ) -> None: ...

class ListPersonTombstoneQueueResponse(_message.Message):
    __slots__ = ("entries",)
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    entries: _containers.RepeatedCompositeFieldContainer[PersonTombstoneQueueEntry]
    def __init__(self, entries: _Optional[_Iterable[_Union[PersonTombstoneQueueEntry, _Mapping]]] = ...) -> None: ...

class DeletePersonsBatchForTeamRequest(_message.Message):
    __slots__ = ("team_id", "batch_size")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    BATCH_SIZE_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    batch_size: int
    def __init__(self, team_id: _Optional[int] = ..., batch_size: _Optional[int] = ...) -> None: ...

class DeletePersonsBatchForTeamResponse(_message.Message):
    __slots__ = ("deleted_count",)
    DELETED_COUNT_FIELD_NUMBER: _ClassVar[int]
    deleted_count: int
    def __init__(self, deleted_count: _Optional[int] = ...) -> None: ...

class DeleteTombstonedPersonsRequest(_message.Message):
    __slots__ = ("team_id", "person_uuids", "max_rows", "bounded_persons")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUIDS_FIELD_NUMBER: _ClassVar[int]
    MAX_ROWS_FIELD_NUMBER: _ClassVar[int]
    BOUNDED_PERSONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_uuids: _containers.RepeatedScalarFieldContainer[str]
    max_rows: int
    bounded_persons: _containers.RepeatedCompositeFieldContainer[VersionBoundedPerson]
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_uuids: _Optional[_Iterable[str]] = ...,
        max_rows: _Optional[int] = ...,
        bounded_persons: _Optional[_Iterable[_Union[VersionBoundedPerson, _Mapping]]] = ...,
    ) -> None: ...

class VersionBoundedPerson(_message.Message):
    __slots__ = ("person_uuid", "max_version")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    MAX_VERSION_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    max_version: int
    def __init__(self, person_uuid: _Optional[str] = ..., max_version: _Optional[int] = ...) -> None: ...

class DeleteTombstonedPersonsResponse(_message.Message):
    __slots__ = (
        "deleted_count",
        "skipped_live_count",
        "blocked_person_uuids",
        "pending_person_uuids",
        "rows_deleted",
        "version_guard_applied",
        "skipped_version_count",
    )
    DELETED_COUNT_FIELD_NUMBER: _ClassVar[int]
    SKIPPED_LIVE_COUNT_FIELD_NUMBER: _ClassVar[int]
    BLOCKED_PERSON_UUIDS_FIELD_NUMBER: _ClassVar[int]
    PENDING_PERSON_UUIDS_FIELD_NUMBER: _ClassVar[int]
    ROWS_DELETED_FIELD_NUMBER: _ClassVar[int]
    VERSION_GUARD_APPLIED_FIELD_NUMBER: _ClassVar[int]
    SKIPPED_VERSION_COUNT_FIELD_NUMBER: _ClassVar[int]
    deleted_count: int
    skipped_live_count: int
    blocked_person_uuids: _containers.RepeatedScalarFieldContainer[str]
    pending_person_uuids: _containers.RepeatedScalarFieldContainer[str]
    rows_deleted: int
    version_guard_applied: bool
    skipped_version_count: int
    def __init__(
        self,
        deleted_count: _Optional[int] = ...,
        skipped_live_count: _Optional[int] = ...,
        blocked_person_uuids: _Optional[_Iterable[str]] = ...,
        pending_person_uuids: _Optional[_Iterable[str]] = ...,
        rows_deleted: _Optional[int] = ...,
        version_guard_applied: bool = ...,
        skipped_version_count: _Optional[int] = ...,
    ) -> None: ...

class SplitPersonRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "distinct_ids_to_split")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_TO_SPLIT_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    distinct_ids_to_split: _containers.RepeatedScalarFieldContainer[str]
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        distinct_ids_to_split: _Optional[_Iterable[str]] = ...,
    ) -> None: ...

class SplitResult(_message.Message):
    __slots__ = ("distinct_id", "new_person_uuid", "new_person_version", "pdi_version", "new_person_created_at_ms")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    NEW_PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    NEW_PERSON_VERSION_FIELD_NUMBER: _ClassVar[int]
    PDI_VERSION_FIELD_NUMBER: _ClassVar[int]
    NEW_PERSON_CREATED_AT_MS_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    new_person_uuid: str
    new_person_version: int
    pdi_version: int
    new_person_created_at_ms: int
    def __init__(
        self,
        distinct_id: _Optional[str] = ...,
        new_person_uuid: _Optional[str] = ...,
        new_person_version: _Optional[int] = ...,
        pdi_version: _Optional[int] = ...,
        new_person_created_at_ms: _Optional[int] = ...,
    ) -> None: ...

class SplitPersonResponse(_message.Message):
    __slots__ = ("splits",)
    SPLITS_FIELD_NUMBER: _ClassVar[int]
    splits: _containers.RepeatedCompositeFieldContainer[SplitResult]
    def __init__(self, splits: _Optional[_Iterable[_Union[SplitResult, _Mapping]]] = ...) -> None: ...

class SetPersonDistinctIdVersionFloorRequest(_message.Message):
    __slots__ = ("team_id", "distinct_id", "min_version")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    MIN_VERSION_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    distinct_id: str
    min_version: int
    def __init__(
        self, team_id: _Optional[int] = ..., distinct_id: _Optional[str] = ..., min_version: _Optional[int] = ...
    ) -> None: ...

class SetPersonDistinctIdVersionFloorResponse(_message.Message):
    __slots__ = ("person",)
    PERSON_FIELD_NUMBER: _ClassVar[int]
    person: Person
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ...) -> None: ...

class PersonVersionFloor(_message.Message):
    __slots__ = ("person_uuid", "min_version")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    MIN_VERSION_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    min_version: int
    def __init__(self, person_uuid: _Optional[str] = ..., min_version: _Optional[int] = ...) -> None: ...

class EnsurePersonVersionFloorsRequest(_message.Message):
    __slots__ = ("team_id", "floors")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    FLOORS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    floors: _containers.RepeatedCompositeFieldContainer[PersonVersionFloor]
    def __init__(
        self, team_id: _Optional[int] = ..., floors: _Optional[_Iterable[_Union[PersonVersionFloor, _Mapping]]] = ...
    ) -> None: ...

class PersonVersionFloorResult(_message.Message):
    __slots__ = ("person_uuid", "outcome", "version")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    outcome: VersionFloorOutcome
    version: int
    def __init__(
        self,
        person_uuid: _Optional[str] = ...,
        outcome: _Optional[_Union[VersionFloorOutcome, str]] = ...,
        version: _Optional[int] = ...,
    ) -> None: ...

class EnsurePersonVersionFloorsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[PersonVersionFloorResult]
    def __init__(self, results: _Optional[_Iterable[_Union[PersonVersionFloorResult, _Mapping]]] = ...) -> None: ...

class FencePersonRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "op_id", "op_type")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    OP_ID_FIELD_NUMBER: _ClassVar[int]
    OP_TYPE_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    op_id: str
    op_type: LifecycleOpType
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        op_id: _Optional[str] = ...,
        op_type: _Optional[_Union[LifecycleOpType, str]] = ...,
    ) -> None: ...

class FencePersonResponse(_message.Message):
    __slots__ = ("sealed",)
    SEALED_FIELD_NUMBER: _ClassVar[int]
    sealed: Person
    def __init__(self, sealed: _Optional[_Union[Person, _Mapping]] = ...) -> None: ...

class FencePersonsRequest(_message.Message):
    __slots__ = ("team_id", "op_id", "op_type", "person_ids")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    OP_ID_FIELD_NUMBER: _ClassVar[int]
    OP_TYPE_FIELD_NUMBER: _ClassVar[int]
    PERSON_IDS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    op_id: str
    op_type: LifecycleOpType
    person_ids: _containers.RepeatedScalarFieldContainer[int]
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        op_id: _Optional[str] = ...,
        op_type: _Optional[_Union[LifecycleOpType, str]] = ...,
        person_ids: _Optional[_Iterable[int]] = ...,
    ) -> None: ...

class FencePersonsResponse(_message.Message):
    __slots__ = ("sealed", "not_found")
    SEALED_FIELD_NUMBER: _ClassVar[int]
    NOT_FOUND_FIELD_NUMBER: _ClassVar[int]
    sealed: _containers.RepeatedCompositeFieldContainer[FencedPersonSeal]
    not_found: _containers.RepeatedScalarFieldContainer[int]
    def __init__(
        self,
        sealed: _Optional[_Iterable[_Union[FencedPersonSeal, _Mapping]]] = ...,
        not_found: _Optional[_Iterable[int]] = ...,
    ) -> None: ...

class FencedPersonSeal(_message.Message):
    __slots__ = ("person_id", "version", "created_at")
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    person_id: int
    version: int
    created_at: int
    def __init__(
        self, person_id: _Optional[int] = ..., version: _Optional[int] = ..., created_at: _Optional[int] = ...
    ) -> None: ...

class ReleaseFenceRequest(_message.Message):
    __slots__ = (
        "team_id",
        "person_id",
        "person_uuid",
        "op_id",
        "outcome",
        "sealed_version",
        "created_at",
        "tombstone_version",
    )
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    OP_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    SEALED_VERSION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONE_VERSION_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    person_uuid: str
    op_id: str
    outcome: ReleaseOutcome
    sealed_version: int
    created_at: int
    tombstone_version: int
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        person_uuid: _Optional[str] = ...,
        op_id: _Optional[str] = ...,
        outcome: _Optional[_Union[ReleaseOutcome, str]] = ...,
        sealed_version: _Optional[int] = ...,
        created_at: _Optional[int] = ...,
        tombstone_version: _Optional[int] = ...,
    ) -> None: ...

class ReleaseFenceResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ReleaseFencesRequest(_message.Message):
    __slots__ = ("team_id", "op_id", "outcome", "persons")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    OP_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    PERSONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    op_id: str
    outcome: ReleaseOutcome
    persons: _containers.RepeatedCompositeFieldContainer[ReleaseFenceItem]
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        op_id: _Optional[str] = ...,
        outcome: _Optional[_Union[ReleaseOutcome, str]] = ...,
        persons: _Optional[_Iterable[_Union[ReleaseFenceItem, _Mapping]]] = ...,
    ) -> None: ...

class ReleaseFenceItem(_message.Message):
    __slots__ = ("person_id", "person_uuid", "sealed_version", "created_at", "tombstone_version")
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    SEALED_VERSION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    TOMBSTONE_VERSION_FIELD_NUMBER: _ClassVar[int]
    person_id: int
    person_uuid: str
    sealed_version: int
    created_at: int
    tombstone_version: int
    def __init__(
        self,
        person_id: _Optional[int] = ...,
        person_uuid: _Optional[str] = ...,
        sealed_version: _Optional[int] = ...,
        created_at: _Optional[int] = ...,
        tombstone_version: _Optional[int] = ...,
    ) -> None: ...

class ReleaseFencesResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SealedSourceSnapshot(_message.Message):
    __slots__ = ("person", "ordinal")
    PERSON_FIELD_NUMBER: _ClassVar[int]
    ORDINAL_FIELD_NUMBER: _ClassVar[int]
    person: Person
    ordinal: int
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ..., ordinal: _Optional[int] = ...) -> None: ...

class FoldPersonDocumentRequest(_message.Message):
    __slots__ = ("team_id", "person_id", "sealed_snapshots", "event_set", "event_set_once", "op_id")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    SEALED_SNAPSHOTS_FIELD_NUMBER: _ClassVar[int]
    EVENT_SET_FIELD_NUMBER: _ClassVar[int]
    EVENT_SET_ONCE_FIELD_NUMBER: _ClassVar[int]
    OP_ID_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    person_id: int
    sealed_snapshots: _containers.RepeatedCompositeFieldContainer[SealedSourceSnapshot]
    event_set: bytes
    event_set_once: bytes
    op_id: str
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        person_id: _Optional[int] = ...,
        sealed_snapshots: _Optional[_Iterable[_Union[SealedSourceSnapshot, _Mapping]]] = ...,
        event_set: _Optional[bytes] = ...,
        event_set_once: _Optional[bytes] = ...,
        op_id: _Optional[str] = ...,
    ) -> None: ...

class FoldPersonDocumentResponse(_message.Message):
    __slots__ = ("person",)
    PERSON_FIELD_NUMBER: _ClassVar[int]
    person: Person
    def __init__(self, person: _Optional[_Union[Person, _Mapping]] = ...) -> None: ...

class DistinctIdRow(_message.Message):
    __slots__ = ("distinct_id", "person_id", "person_uuid", "version", "is_deleted", "person_is_deleted")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    IS_DELETED_FIELD_NUMBER: _ClassVar[int]
    PERSON_IS_DELETED_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    person_id: int
    person_uuid: str
    version: int
    is_deleted: bool
    person_is_deleted: bool
    def __init__(
        self,
        distinct_id: _Optional[str] = ...,
        person_id: _Optional[int] = ...,
        person_uuid: _Optional[str] = ...,
        version: _Optional[int] = ...,
        is_deleted: bool = ...,
        person_is_deleted: bool = ...,
    ) -> None: ...

class GetDistinctIdRowsRequest(_message.Message):
    __slots__ = ("team_id", "distinct_ids", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    distinct_ids: _containers.RepeatedScalarFieldContainer[str]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[str]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class GetDistinctIdRowsResponse(_message.Message):
    __slots__ = ("rows",)
    ROWS_FIELD_NUMBER: _ClassVar[int]
    rows: _containers.RepeatedCompositeFieldContainer[DistinctIdRow]
    def __init__(self, rows: _Optional[_Iterable[_Union[DistinctIdRow, _Mapping]]] = ...) -> None: ...

class ResolvePersonIdsRequest(_message.Message):
    __slots__ = ("team_id", "distinct_ids", "read_options")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    distinct_ids: _containers.RepeatedScalarFieldContainer[str]
    read_options: _common_pb2.ReadOptions
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[str]] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
    ) -> None: ...

class ResolvedPersonId(_message.Message):
    __slots__ = ("distinct_id", "person_id")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    person_id: int
    def __init__(self, distinct_id: _Optional[str] = ..., person_id: _Optional[int] = ...) -> None: ...

class ResolvePersonIdsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[ResolvedPersonId]
    def __init__(self, results: _Optional[_Iterable[_Union[ResolvedPersonId, _Mapping]]] = ...) -> None: ...

class PersonListEntry(_message.Message):
    __slots__ = ("id", "uuid", "version", "is_deleted", "has_live_distinct_ids", "created_at_ms")
    ID_FIELD_NUMBER: _ClassVar[int]
    UUID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    IS_DELETED_FIELD_NUMBER: _ClassVar[int]
    HAS_LIVE_DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_MS_FIELD_NUMBER: _ClassVar[int]
    id: int
    uuid: str
    version: int
    is_deleted: bool
    has_live_distinct_ids: bool
    created_at_ms: int
    def __init__(
        self,
        id: _Optional[int] = ...,
        uuid: _Optional[str] = ...,
        version: _Optional[int] = ...,
        is_deleted: bool = ...,
        has_live_distinct_ids: bool = ...,
        created_at_ms: _Optional[int] = ...,
    ) -> None: ...

class ListPersonsForTeamRequest(_message.Message):
    __slots__ = ("team_id", "after_person_id", "limit", "read_options", "before_person_id")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    AFTER_PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    READ_OPTIONS_FIELD_NUMBER: _ClassVar[int]
    BEFORE_PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    after_person_id: int
    limit: int
    read_options: _common_pb2.ReadOptions
    before_person_id: int
    def __init__(
        self,
        team_id: _Optional[int] = ...,
        after_person_id: _Optional[int] = ...,
        limit: _Optional[int] = ...,
        read_options: _Optional[_Union[_common_pb2.ReadOptions, _Mapping]] = ...,
        before_person_id: _Optional[int] = ...,
    ) -> None: ...

class ListPersonsForTeamResponse(_message.Message):
    __slots__ = ("persons", "next_after_person_id")
    PERSONS_FIELD_NUMBER: _ClassVar[int]
    NEXT_AFTER_PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    persons: _containers.RepeatedCompositeFieldContainer[PersonListEntry]
    next_after_person_id: int
    def __init__(
        self,
        persons: _Optional[_Iterable[_Union[PersonListEntry, _Mapping]]] = ...,
        next_after_person_id: _Optional[int] = ...,
    ) -> None: ...

class RaisePersonVersionFloorsRequest(_message.Message):
    __slots__ = ("team_id", "floors")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    FLOORS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    floors: _containers.RepeatedCompositeFieldContainer[PersonVersionFloor]
    def __init__(
        self, team_id: _Optional[int] = ..., floors: _Optional[_Iterable[_Union[PersonVersionFloor, _Mapping]]] = ...
    ) -> None: ...

class RaisePersonVersionFloorResult(_message.Message):
    __slots__ = ("person_uuid", "outcome", "version")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    outcome: RaiseOutcome
    version: int
    def __init__(
        self,
        person_uuid: _Optional[str] = ...,
        outcome: _Optional[_Union[RaiseOutcome, str]] = ...,
        version: _Optional[int] = ...,
    ) -> None: ...

class RaisePersonVersionFloorsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[RaisePersonVersionFloorResult]
    def __init__(
        self, results: _Optional[_Iterable[_Union[RaisePersonVersionFloorResult, _Mapping]]] = ...
    ) -> None: ...

class RestoredPerson(_message.Message):
    __slots__ = ("person_uuid", "properties", "created_at_ms", "is_identified", "version", "distinct_ids")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_MS_FIELD_NUMBER: _ClassVar[int]
    IS_IDENTIFIED_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    properties: bytes
    created_at_ms: int
    is_identified: bool
    version: int
    distinct_ids: _containers.RepeatedCompositeFieldContainer[RestoredDistinctId]
    def __init__(
        self,
        person_uuid: _Optional[str] = ...,
        properties: _Optional[bytes] = ...,
        created_at_ms: _Optional[int] = ...,
        is_identified: bool = ...,
        version: _Optional[int] = ...,
        distinct_ids: _Optional[_Iterable[_Union[RestoredDistinctId, _Mapping]]] = ...,
    ) -> None: ...

class RestoredDistinctId(_message.Message):
    __slots__ = ("distinct_id", "version")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    version: int
    def __init__(self, distinct_id: _Optional[str] = ..., version: _Optional[int] = ...) -> None: ...

class RestorePersonsRequest(_message.Message):
    __slots__ = ("team_id", "persons")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    PERSONS_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    persons: _containers.RepeatedCompositeFieldContainer[RestoredPerson]
    def __init__(
        self, team_id: _Optional[int] = ..., persons: _Optional[_Iterable[_Union[RestoredPerson, _Mapping]]] = ...
    ) -> None: ...

class RestorePersonResult(_message.Message):
    __slots__ = ("person_uuid", "outcome", "person_id", "version", "restored_distinct_ids")
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    PERSON_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    RESTORED_DISTINCT_IDS_FIELD_NUMBER: _ClassVar[int]
    person_uuid: str
    outcome: RestoreOutcome
    person_id: int
    version: int
    restored_distinct_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(
        self,
        person_uuid: _Optional[str] = ...,
        outcome: _Optional[_Union[RestoreOutcome, str]] = ...,
        person_id: _Optional[int] = ...,
        version: _Optional[int] = ...,
        restored_distinct_ids: _Optional[_Iterable[str]] = ...,
    ) -> None: ...

class RestorePersonsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[RestorePersonResult]
    def __init__(self, results: _Optional[_Iterable[_Union[RestorePersonResult, _Mapping]]] = ...) -> None: ...

class DistinctIdWrite(_message.Message):
    __slots__ = ("distinct_id", "action", "person_uuid", "min_version", "expected_version")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    PERSON_UUID_FIELD_NUMBER: _ClassVar[int]
    MIN_VERSION_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_VERSION_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    action: DistinctIdWriteAction
    person_uuid: str
    min_version: int
    expected_version: int
    def __init__(
        self,
        distinct_id: _Optional[str] = ...,
        action: _Optional[_Union[DistinctIdWriteAction, str]] = ...,
        person_uuid: _Optional[str] = ...,
        min_version: _Optional[int] = ...,
        expected_version: _Optional[int] = ...,
    ) -> None: ...

class WriteDistinctIdsRequest(_message.Message):
    __slots__ = ("team_id", "writes")
    TEAM_ID_FIELD_NUMBER: _ClassVar[int]
    WRITES_FIELD_NUMBER: _ClassVar[int]
    team_id: int
    writes: _containers.RepeatedCompositeFieldContainer[DistinctIdWrite]
    def __init__(
        self, team_id: _Optional[int] = ..., writes: _Optional[_Iterable[_Union[DistinctIdWrite, _Mapping]]] = ...
    ) -> None: ...

class DistinctIdWriteResult(_message.Message):
    __slots__ = ("distinct_id", "outcome", "row")
    DISTINCT_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    ROW_FIELD_NUMBER: _ClassVar[int]
    distinct_id: str
    outcome: DistinctIdWriteOutcome
    row: DistinctIdRow
    def __init__(
        self,
        distinct_id: _Optional[str] = ...,
        outcome: _Optional[_Union[DistinctIdWriteOutcome, str]] = ...,
        row: _Optional[_Union[DistinctIdRow, _Mapping]] = ...,
    ) -> None: ...

class WriteDistinctIdsResponse(_message.Message):
    __slots__ = ("results",)
    RESULTS_FIELD_NUMBER: _ClassVar[int]
    results: _containers.RepeatedCompositeFieldContainer[DistinctIdWriteResult]
    def __init__(self, results: _Optional[_Iterable[_Union[DistinctIdWriteResult, _Mapping]]] = ...) -> None: ...
