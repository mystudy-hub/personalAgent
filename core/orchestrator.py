"""Build validated execution plans for the V1.0 CSV fixture and V1.1 general repo_change template."""

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.project_inspector import validate_repo_relative_path


class PlanParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["csv_blank_line"]
    source_file: Literal["csv_import.py"]
    test: Literal["unittest"]


class RepoChangeParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["repo_change"]
    target_files: list[str] = Field(min_length=1, max_length=20)
    require_failing_baseline: bool = False

    @field_validator("target_files")
    @classmethod
    def _clean_paths(cls, values: list[str]) -> list[str]:
        cleaned = [validate_repo_relative_path(item) for item in values]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate paths in target_files")
        return cleaned


AnyPlanParameters = Annotated[
    Union[PlanParameters, RepoChangeParameters],
    Field(discriminator="template"),
]


def build_plan(project_id: str, parameters: PlanParameters | RepoChangeParameters,
               *, allowed_paths: list[str] | None = None) -> dict:
    if parameters.project_id != project_id:
        raise ValueError("Template parameters must reference the task's registered project")
    if isinstance(parameters, RepoChangeParameters):
        if allowed_paths is not None:
            allowed_set = set(allowed_paths)
            unauthorized = [p for p in parameters.target_files if p not in allowed_set]
            if unauthorized:
                raise ValueError(f"Target files outside project allowed_paths: {unauthorized}")
        files_label = ", ".join(parameters.target_files)
        return {
            "template": "repo_change",
            "project_id": project_id,
            "target_files": list(parameters.target_files),
            "require_failing_baseline": parameters.require_failing_baseline,
            "nodes": [
                {
                    "id": "research", "role": "Research", "depends_on": [],
                    "input": files_label, "artifact": "findings",
                    "acceptance": f"Inspect {files_label} and locate the exact change points.",
                },
                {
                    "id": "coding", "role": "Coding", "depends_on": ["research"],
                    "input": "findings", "artifact": "candidate",
                    "acceptance": f"Modify only authorized files ({files_label}) and pass the registered test command.",
                },
                {
                    "id": "review", "role": "Review", "depends_on": ["coding"],
                    "input": "candidate", "artifact": "review",
                    "acceptance": "Verify the candidate diff and host regression outcomes.",
                },
            ],
        }
    return {
        "template": parameters.template,
        "project_id": project_id,
        "nodes": [
            {
                "id": "research", "role": "Research", "depends_on": [],
                "input": parameters.source_file, "artifact": "findings",
                "acceptance": "Locate the CSV parsing code and confirm the blank-line failure.",
            },
            {
                "id": "coding", "role": "Coding", "depends_on": ["research"],
                "input": "findings", "artifact": "candidate",
                "acceptance": f"Modify only {parameters.source_file} and pass the registered {parameters.test} regression.",
            },
            {
                "id": "review", "role": "Review", "depends_on": ["coding"],
                "input": "candidate", "artifact": "review",
                "acceptance": "Check the candidate diff, failing baseline and passing regression.",
            },
        ],
    }


def parse_model_plan(project_id: str, answer: str) -> dict:
    text = answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return build_plan(project_id, PlanParameters.model_validate_json(text))
