-- The property definition metadata table that Django's event_definitions app owns
CREATE TABLE event_definitions_propertydefinitionmetadata (
    property_definition_id UUID PRIMARY KEY,
    team_id integer NOT NULL,
    description text,
    updated_at timestamp with time zone,
    updated_by_id integer,
    verified boolean NOT NULL,
    verified_at timestamp with time zone,
    verified_by_id integer,
    hidden boolean
);
