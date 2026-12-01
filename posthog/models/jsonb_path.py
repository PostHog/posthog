import json
from collections.abc import Mapping
from typing import Any

from django.db import models


def jsonb_path_exists(field: str, path: str, variables: Mapping[str, Any]) -> models.Func:
    """`jsonb_path_exists(field, path, variables)` as a boolean expression for `.filter()`.

    The path and the variables go to Postgres as bind parameters, so neither needs escaping.
    """
    return models.Func(
        models.F(field),
        # Postgres types a plain parameter as text, and jsonb_path_exists takes jsonpath and jsonb.
        models.Func(models.Value(path), template="%(expressions)s::jsonpath", output_field=models.TextField()),
        models.Func(
            models.Value(json.dumps(variables)), template="%(expressions)s::jsonb", output_field=models.TextField()
        ),
        function="jsonb_path_exists",
        output_field=models.BooleanField(),
    )
