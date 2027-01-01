"""Native Hermes tools for the Crux decision laboratory."""
import json
from typing import Annotated

from hermes_sdk import Plugin, ToolCall, ToolParams
from pydantic import Field, PrivateAttr, WithJsonSchema, model_validator

from . import crux_engine as engine
from . import crux_store as store

plugin = Plugin()
plugin.skill('decision-lab', 'skills/decision-lab/SKILL.md',
             description='Build and explore an explicit decision model with exact affine thresholds and hard requirements.')

StudyId = Annotated[str, Field(description='The immutable study id returned by crux_create.')]
StudyObject = Annotated[dict, WithJsonSchema({'type': 'object'})]
# In JSON Schema, number already includes integers; retain the original numeric
# type at runtime so Crux's own finite-range checks see the exact input.
Number = Annotated[int | float, WithJsonSchema({'type': 'number'})]


class CruxParams(ToolParams, extra='ignore'):
    _oversized: bool = PrivateAttr(default=False)

    @model_validator(mode='wrap')
    @classmethod
    def measure_payload(cls, value, validate):
        result = validate(value)
        # Include ignored keys in the size limit, as the original handler did.
        if isinstance(value, dict):
            result._oversized = len(json.dumps(value, allow_nan=False).encode()) > 131072
        return result

    def supplied(self):
        if self._oversized:
            raise ValueError('arguments must be an object of at most 128 KiB')
        return self.model_dump(exclude_unset=True)


class CreateParams(CruxParams):
    study: StudyObject = Field(description='Full study object as documented in hermes-crux:decision-lab. Formulas are {constant,coefficients:{assumption_id:number}}.')


class InspectParams(CruxParams):
    study_id: StudyId = Field(default_factory=str)


class PointParams(CruxParams):
    study_id: StudyId
    values: dict[str, Number] = Field(default_factory=dict, description='Assumption id to numeric value within its declared range.')
    axis: str = Field(default_factory=str, description='Assumption id for exact one-axis analysis.')
    enabled_constraint_ids: list[str] = Field(default_factory=list, description='Optional subset of hard requirements. Omission enables all.')


class EvaluateParams(PointParams):
    axes: list[str] = Field(default_factory=list, validate_default=False, min_length=2, max_length=2,
                            description='Two assumption ids for an explicitly sampled atlas.')
    resolution: int = Field(default_factory=lambda: 33, ge=5, le=61)
    _original_resolution: float | None = PrivateAttr(default=None)

    @model_validator(mode='wrap')
    @classmethod
    def measure_payload(cls, value, validate):
        resolution = value.get('resolution') if isinstance(value, dict) else None
        if type(resolution) is float and resolution.is_integer():
            # The SDK retries whole floats as integers. Do that on a copy so
            # the size guard and Crux still see the original input.
            result = super().measure_payload(value, lambda raw: validate({**raw, 'resolution': int(resolution)}))
            result._original_resolution = resolution
            return result
        return super().measure_payload(value, validate)

    def supplied(self):
        args = super().supplied()
        if self._original_resolution is not None:
            args['resolution'] = self._original_resolution
        return args


class SnapshotParams(PointParams):
    label: str = Field(default_factory=lambda: 'Saved position')


def tool_result(run):
    try:
        result = run()
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        result = {'error': str(exc), 'hint': 'Read the hermes-crux:decision-lab skill for the bounded affine schema.'}
    return json.dumps(result, allow_nan=False)


@plugin.tool(toolset=store.PLUGIN_ID)
def crux_create(ctx: ToolCall, params: CreateParams):
    """Create an immutable affine decision study. Define finite candidates, numeric assumption ranges, explicit metric formulas, hard requirements and one min/max objective. No hidden scoring or code execution."""
    def run():
        study = engine.validate_study(params.supplied()['study'])
        result = store.create(study, services=ctx.services)
        identifier = result['study']['id']
        result['directive'] = f'::crux{{id="{identifier}"}}'
        store.emit_changed(ctx.services, identifier)
        return result
    return tool_result(run)


@plugin.tool(toolset=store.PLUGIN_ID)
def crux_inspect(ctx: ToolCall, params: InspectParams):
    """List Crux studies or read a full model and its saved positions."""
    def run():
        args = params.supplied()
        if 'study_id' in args:
            return store.get(args['study_id'], services=ctx.services)
        return store.list_studies(services=ctx.services)
    return tool_result(run)


@plugin.tool(toolset=store.PLUGIN_ID)
def crux_evaluate(ctx: ToolCall, params: EvaluateParams):
    """Evaluate a stored study; optionally compute all analytic axis boundaries or a sampled two-axis atlas. Input ranges are not probabilities."""
    def run():
        args = params.supplied()
        saved = store.get(params.study_id, services=ctx.services)
        return dict(engine.evaluate(saved['study'], args), study_id=params.study_id, version=saved['version'])
    return tool_result(run)


@plugin.tool(toolset=store.PLUGIN_ID)
def crux_snapshot(ctx: ToolCall, params: SnapshotParams):
    """Save an immutable input position and its exact point result for later comparison."""
    def run():
        args = params.supplied()
        saved = store.get(params.study_id, services=ctx.services)
        request = {key: args[key] for key in ('values', 'axis', 'enabled_constraint_ids') if key in args}
        evaluation = engine.evaluate(saved['study'], request)
        result = store.snapshot(params.study_id, engine.text(params.label, 'label'),
                                evaluation['point']['values'], evaluation, services=ctx.services)
        store.emit_changed(ctx.services, params.study_id)
        return result
    return tool_result(run)
