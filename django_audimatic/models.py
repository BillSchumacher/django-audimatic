from __future__ import annotations

import pgtrigger
from weakref import WeakKeyDictionary

from django.contrib.auth import get_user_model
from django.contrib.postgres.fields import HStoreField
from django.core import checks
from django.db import models
from django.db.models import ExpressionWrapper, F
from django.db.models.signals import m2m_changed

import datetime
from django.utils.dateparse import parse_date, parse_datetime
from django.conf import settings


class AuditTrail(models.Model):
    """
    An audit trail model mixin, no fields except for a timestamp
    perhaps should be added to tables that utilize this.

    If this data will be accessed frequently consider an IndexedAuditTrail instead.
    """

    before = HStoreField()
    after = HStoreField()

    class Meta:
        abstract = True


class IndexedAuditTrail(models.Model):
    """
    An indexed audit trail model mixin, no fields except for a timestamp
    perhaps should be added to tables that utilize this.
    """

    before = HStoreField(db_index=True)
    after = HStoreField(db_index=True)

    class Meta:
        abstract = True


TRIGGER_SQL = """
    INSERT INTO {meta.audit_table._meta.db_table}(before, after)
        SELECT hstore(old), hstore(new);
    RETURN new;
"""

CRUD_TRIGGERS = [
    pgtrigger.Trigger(
        name="track_history_create",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Insert,
        func=pgtrigger.Func(TRIGGER_SQL),
    ),
    pgtrigger.Trigger(
        name="track_history_update",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Update,
        func=pgtrigger.Func(TRIGGER_SQL),
    ),
    pgtrigger.Trigger(
        name="track_history_delete",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Delete,
        func=pgtrigger.Func(TRIGGER_SQL),
    ),
]


class AuditTrigger(models.Model):
    """ """

    class Meta:
        abstract = True
        triggers = CRUD_TRIGGERS
        audit_table = None

    @staticmethod
    def _ensure_dict(raw) -> dict:
        """
        Ensures that the input is a dict.
        If it's a string (such as serialized hstore), attempts to parse using regex for key=>value pairs.
        Falls back to ast.literal_eval for legacy or odd encodings.
        If input is already a dict, returns it as-is.
        """
        import ast
        import re

        if isinstance(raw, dict):
            return raw
        if raw is None:
            return {}

        # If it's already an HStore-like dict
        if hasattr(raw, "items"):
            return dict(raw.items())

        # If it's a string, try regex for key=>value pairs
        if isinstance(raw, str):
            # Improved regex: key=>value pairs, allowing quoted/unquoted, optional spaces, robust comma delimiting
            # e.g. 'foo => "bar", "baz"=>123'
            pattern = r'\s*(".*?"|\w+)\s*=>\s*(NULL|".*?"|\d+|true|false|\w+)\s*(?:,|$)'
            matches = re.findall(pattern, raw)
            if matches:
                result = {}
                for k, v in matches:
                    k = k.strip('"') if k.startswith('"') and k.endswith('"') else k
                    if v == "NULL":
                        result[k] = None
                    elif v.startswith('"') and v.endswith('"'):
                        result[k] = v.strip('"')
                    elif v in ("true", "false"):
                        result[k] = v
                    else:
                        result[k] = v
                return result
            # Fall back to ast.literal_eval as last resort
            try:
                parsed = ast.literal_eval(raw)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        # If it's something else, try to coerce to dict.
        try:
            return dict(raw)
        except Exception:
            return {}

    @classmethod
    def _dict_to_field_values(cls, data) -> dict:
        """
        Convert hstore dict (all string values) to correct Python types for model fields.
        Handles numeric, boolean, date, datetime, and other conversions robustly.
        """
        data = cls._ensure_dict(data)
        if not data:
            return {}

        field_values = {}
        for key, value in data.items():
            try:
                field = cls._meta.get_field(key)
            except Exception:
                continue  # skip fields not on the model

            if value is None:
                field_values[key] = None
                continue

            try:
                # Integer fields
                if isinstance(field, (
                    models.IntegerField, models.BigIntegerField, models.SmallIntegerField,
                    models.PositiveIntegerField, models.PositiveSmallIntegerField, models.AutoField
                )):
                    field_values[key] = int(value)
                # Float/Decimal fields
                elif isinstance(field, (models.FloatField, models.DecimalField)):
                    field_values[key] = float(value)
                # Boolean fields: accept true/false/1/0, raise error for invalid
                elif isinstance(field, models.BooleanField):
                    if isinstance(value, bool):
                        field_values[key] = value
                    else:
                        val_str = str(value).strip().lower()
                        if val_str in ("true", "1"):
                            field_values[key] = True
                        elif val_str in ("false", "0"):
                            field_values[key] = False
                        else:
                            raise ValueError(f"Cannot coerce value '{value}' to bool for field '{key}'")
                # DateField
                elif isinstance(field, models.DateField) and not isinstance(field, models.DateTimeField):
                    # Try Django's parse_date
                    parsed = parse_date(value)
                    if parsed is not None:
                        field_values[key] = parsed
                    else:
                        # Try formats from settings.DATE_INPUT_FORMATS
                        for fmt in getattr(settings, 'DATE_INPUT_FORMATS', []):
                            try:
                                dt = datetime.datetime.strptime(value, fmt).date()
                                field_values[key] = dt
                                break
                            except Exception:
                                continue
                        else:
                            raise ValueError(f"Cannot parse date '{value}' for field '{key}'")
                # DateTimeField
                elif isinstance(field, models.DateTimeField):
                    parsed = parse_datetime(value)
                    if parsed is not None:
                        field_values[key] = parsed
                    else:
                        # Try formats from settings.DATETIME_INPUT_FORMATS
                        for fmt in getattr(settings, 'DATETIME_INPUT_FORMATS', []):
                            try:
                                dt = datetime.datetime.strptime(value, fmt)
                                field_values[key] = dt
                                break
                            except Exception:
                                continue
                        else:
                            raise ValueError(f"Cannot parse datetime '{value}' for field '{key}'")
                else:
                    field_values[key] = value
            except Exception as e:
                field_values[key] = value  # Fallback: store as original string
        return field_values

    def restore_from_audit(self, audit_row_id: int, fields: list[str] | None = None, user=None):
        """
        Restore selected fields of this object from a specific audit row entry.
        Only updates the provided fields, does not recreate or delete the object.
        Logs the partial_restore action.
        """
        audit_table = self.get_audit_table()
        if audit_table is None:
            raise ValueError("Audit table not configured for this model.")

        audit_row = audit_table.objects.get(pk=audit_row_id)
        before = self._ensure_dict(audit_row.before)
        after = self._ensure_dict(audit_row.after)

        # Choose snapshot: if audit_row.before['id'] == str(self.id) then use before, else after
        snapshot = before if before.get("id") == str(self.id) else after
        snapshot = self._ensure_dict(snapshot)

        available_fields = set(snapshot.keys()) - {"id"}
        if fields is not None:
            target_fields = available_fields & set(fields)
        else:
            target_fields = available_fields

        for field in target_fields:
            value_str = snapshot[field]
            converted = self.__class__._dict_to_field_values({field: value_str})[field]
            setattr(self, field, converted)
        self.save()

        # Log the action
        AuditActions.objects.create(
            action="partial_restore",
            audit_table=audit_table._meta.db_table,
            audit_row_id=audit_row.id,
            user=user,
        )
        return self

    @classmethod
    def restore(cls, audit_entry, user=None):
        """
        Restore the object state to the state captured by the audit_entry.
        If audit_entry is an int, loads from audit table.
        Returns the affected object (or None if not applicable).
        """
        audit_table = cls.get_audit_table()
        if audit_table is None:
            raise ValueError("Audit table not configured for this model.")

        # Load the audit entry if pk is given
        if isinstance(audit_entry, int):
            try:
                audit_row = audit_table.objects.using("default").get(pk=audit_entry)
            except audit_table.DoesNotExist:
                # Return None if not found (user can opt to raise custom error here)
                return None
        else:
            audit_row = audit_entry

        before = cls._ensure_dict(audit_row.before)
        after = cls._ensure_dict(audit_row.after)

        # Determine type of audit event
        before_has_id = before.get("id") is not None
        after_has_id = after.get("id") is not None

        obj = None

        if before_has_id and not after_has_id:
            # Deletion: recreate object from before
            field_values = cls._dict_to_field_values(before)
            obj = cls.objects.using("default").create(**field_values)
            action = "restore"
        elif not before_has_id and after_has_id:
            # Insertion: remove the inserted object
            try:
                obj = cls.objects.using("default").get(pk=after["id"])
                obj.delete()
            except cls.DoesNotExist:
                obj = None
            action = "restore"
        elif before_has_id and after_has_id:
            # Update: set fields to 'before' values
            try:
                obj = cls.objects.using("default").get(pk=before["id"])
                field_values = cls._dict_to_field_values(before)
                for k, v in field_values.items():
                    setattr(obj, k, v)
                obj.save()
            except cls.DoesNotExist:
                obj = None
            action = "restore"
        else:
            # Unrecognized or empty entry
            action = "restore"
            obj = None

        # Log the restore action with robust error handling
        try:
            AuditActions.objects.using("default").create(
                action=action,
                audit_table=audit_table._meta.db_table,
                audit_row_id=audit_row.id,
                user=user,
            )
        except Exception as e:
            raise RuntimeError(f"Failed to log AuditActions for restore: {e}")
        return obj

    @classmethod
    def check(cls, **kwargs):
        """

        :param kwargs:
        :return:
        """
        errors = super().check(**kwargs)
        errors.extend(cls._check_audit_table(**kwargs))
        errors.extend(cls._check_audit_triggers(**kwargs))
        return errors

    @classmethod
    def _check_audit_table(cls, **kwargs) -> list[checks.Error]:
        """

        :param kwargs:
        :return:
        """
        audit_table = cls.get_audit_table()
        if not audit_table:
            return [
                checks.Error(
                    "no audit table.",
                    hint=f"No audit table defined for {cls}, define an audit_table in the Meta class.",
                    obj=cls,
                    id="django_audimatic.E001",
                )
            ]
        return []

    @classmethod
    def _check_audit_triggers(cls, **kwargs) -> list[checks.Error]:
        """

        :param kwargs:
        :return:
        """
        audit_triggers = cls._get_triggers()
        if not audit_triggers:
            return [
                checks.Error(
                    "no triggers.",
                    hint=f"No triggers defined for {cls}, "
                    "does your Meta class inherit from `AuditTrigger.Meta`?",
                    obj=cls,
                    id="django_audimatic.E002",
                )
            ]
        return []

    @classmethod
    def get_audit_table(cls) -> None | models.Model:
        """

        :return:
        """
        return getattr(cls._meta, "audit_table", None)

    @classmethod
    def _get_triggers(cls) -> list:
        """

        :return:
        """
        return getattr(cls._meta, "triggers", None)

    def get_audit_trail(self) -> models.QuerySet:
        """

        :return:
        """
        audit_table = self.get_audit_table()
        pk = self.id
        return (
            (
                audit_table.objects.filter(before__id__contains=pk)
                | audit_table.objects.filter(after__id__contains=pk)
            )
            .annotate(
                diff=ExpressionWrapper(
                    F("after") - F("before"), output_field=HStoreField()
                )
            )
            .all()
        )

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Do not register for abstract classes
        if getattr(cls._meta, 'abstract', False):
            return
        audit_options = getattr(cls._meta, 'audit_options', {})
        track_m2m = audit_options.get('track_m2m', True)
        if not track_m2m:
            return
        # Register m2m signal handlers for all ManyToMany fields
        for field in getattr(cls._meta, 'many_to_many', []):
            m2m_changed.connect(
                _handle_m2m_changed,
                sender=field.remote_field.through,
                weak=False,
            )


class AuditActions(models.Model):
    """Tracks actions performed on a table.

    When a record is restored from an audit trail, etc.
    """

    action = models.CharField(max_length=128)
    audit_table = models.CharField(max_length=128)
    audit_row_id = models.BigIntegerField()
    timestamp = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(
        get_user_model(), on_delete=models.DO_NOTHING, null=True, blank=True
    )


# --- M2M Audit Tracking ---

_M2M_BEFORE_CACHE: "WeakKeyDictionary[models.Model, dict[str, set[int]]]" = WeakKeyDictionary()  # pragma: no cover

def _handle_m2m_changed(sender, **kwargs):
    instance = kwargs.get('instance')
    action = kwargs.get('action')
    field = kwargs.get('field')
    # pk_set = kwargs.get('pk_set', set())  # Removed: unused variable for lint compliance
    if not instance or not field:
        return

    field_name = field.name

    # For pre_ actions, store the current relation set
    if action in ('pre_add', 'pre_remove', 'pre_clear'):
        current_ids = set(getattr(instance, field_name).values_list('pk', flat=True))
        if instance not in _M2M_BEFORE_CACHE:
            _M2M_BEFORE_CACHE[instance] = {}
        _M2M_BEFORE_CACHE[instance][field_name] = current_ids

    # For post_ actions, compare and write audit if changed
    elif action in ('post_add', 'post_remove', 'post_clear'):
        before = set()
        before_dict = {}
        after_dict = {}
        if instance in _M2M_BEFORE_CACHE and field_name in _M2M_BEFORE_CACHE[instance]:
            before = _M2M_BEFORE_CACHE[instance][field_name]
        after = set(getattr(instance, field_name).values_list('pk', flat=True))
        if before != after:
            before_dict = {f"{field_name}_{pk}": "1" for pk in before}
            after_dict = {f"{field_name}_{pk}": "1" for pk in after}
            audit_table = instance.get_audit_table()
            if audit_table:
                audit_table.objects.create(before=before_dict, after=after_dict)
        # Clean up
        if instance in _M2M_BEFORE_CACHE and field_name in _M2M_BEFORE_CACHE[instance]:
            del _M2M_BEFORE_CACHE[instance][field_name]
        if instance in _M2M_BEFORE_CACHE and not _M2M_BEFORE_CACHE[instance]:
            del _M2M_BEFORE_CACHE[instance]