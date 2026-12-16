# fhir-repair

`fhir-repair` is a Python library and command-line tool for repairing FHIR R4
resources. It sends a resource to a HAPI FHIR validator, tries to correct the
errors HAPI reports, and returns the edited resource along with any errors
that remain.

The default rules handle malformed dates, decimal values, single-item arrays,
telecom prefixes, Coding objects in CodeableConcept fields, and common
identifier system labels. They run without an LLM or an API key.

For example, when HAPI flags `Patient.birthDate`, the date rule can turn
`"1990-3-5"` into `"1990-03-05"`. It leaves `"03/05/1990"` alone because either
number could be the month.

## Quickstart

Start in a Python 3.11 or later virtual environment. The example uses
Docker Compose to start HAPI FHIR 7.4.0. If you already have a validator,
skip the Docker step and set `HAPI_BASE_URL` to its FHIR base URL.
The CLI also accepts `--hapi-url`.

```bash
git clone https://github.com/aravpanwar/fhir-repair.git
cd fhir-repair
python -m pip install -e .
docker compose -f docker/docker-compose.yml up -d hapi
```

The local HAPI server can take a minute or two to start. Wait until this
request succeeds.

```bash
curl -fsS http://localhost:8080/fhir/metadata
```

### Repair a sample resource

The repository includes a synthetic Patient resource with an unpadded birth date.

```bash
fhir-repair fix tests/fixtures/patient_invalid_date.json --out fixed.json
fhir-repair validate fixed.json
```

Open `fixed.json` to inspect the result. If HAPI flags the date and the rule
applies, the `birthDate` field will contain `"1990-03-05"`. If HAPI accepts the
input on the first pass, the tool returns it unchanged and skips the audit file.

Omit `--out` to print the resource as JSON. The repair summary goes to stderr.
**Check the exit code even when an output file exists.** A partial repair
also produces output.

| Exit code | Meaning |
| --- | --- |
| `0` | The validator reported no remaining errors. |
| `1` | Validation errors remain. |
| `2` | The command failed, for example because the input was unreadable or the validator was unreachable. |

### Use the Python library

```python
import json
from pathlib import Path

from fhir_repair import Repairer
from fhir_repair.validators.hapi import HapiRestValidator

path = Path("tests/fixtures/patient_invalid_date.json")
patient = json.loads(path.read_text(encoding="utf-8"))

validator = HapiRestValidator()
try:
    result = Repairer(validator=validator).repair(patient)
finally:
    validator.close()

print(result.fixed_resource["birthDate"])
for action in result.audit:
    print(action.strategy, action.risk, action.explanation)
for error in result.unresolved:
    print(error.location, error.message)
```

## Configuration

The [dispatch table](docs/dispatch-table.md) maps a validator issue code to
one or more repair strategies. HAPI uses `processing` for many different
errors. The tool tries the listed strategies in order until one accepts the
error. After a batch of changes, it validates the resource again.

To try only the date and decimal rules, save this as `repair-config.yaml`.

```yaml
strategies:
  processing:
    - deterministic.normalize_date
    - deterministic.normalize_decimal
  unknown-error: refuse
```

```bash
fhir-repair fix tests/fixtures/patient_invalid_date.json --config repair-config.yaml
```

A `strategies` section replaces the default table. Omit it to keep all six
built-in rules. The [example configuration](examples/repair-config.yaml)
also covers validation profiles, permissions, call limits and audit paths.

### Optional LLM strategies

The three LLM strategies handle different kinds of errors.

- `llm.suggest_terminology_match` suggests a replacement code.
- `llm.resolve_invariant` proposes removing an element when two fields
  conflict. It requires `allow_change_existing_clinical_value`, which is
  disabled by default.
- `llm` proposes a replacement value at the reported error location.

To enable one, install the provider extra, configure `llm` and add the
strategy to the dispatch table. To try rules first, list them before
the LLM strategy.

| Provider setting | Install from the checkout |
| --- | --- |
| `anthropic` | `python -m pip install -e ".[anthropic]"` |
| `openai`, `deepseek` or `on-prem` | `python -m pip install -e ".[openai]"` |
| `bedrock` | `python -m pip install -e ".[bedrock]"` |

The LLM can receive the **full resource**, including fields unrelated to
the error. Check the provider and endpoint before enabling it. Some providers
use a default endpoint if you omit the URL. Keep credentials out of YAML
by referencing environment variables such as `${LLM_API_KEY}`.

The `hallucination_guard` settings control which strategies may run. A
permitted strategy can still suggest an incorrect value that passes validation.
For example, the tool does not independently verify that a suggested code
belongs to the required ValueSet. Review edits before using the output.

## Audit logs and deployment

By default, repairs that begin with validation errors write JSON Lines files
under `./audit-logs/`. The [audit schema](docs/audit-log-schema.md) describes
the recorded actions, including before and after values. Protect these files
as you would the input records. Keep patient data out of issues, pull requests
and test fixtures.

The optional FastAPI service can use the same local validator.

```bash
python -m pip install -e ".[service]"
python -m uvicorn fhir_repair.service:app --host 127.0.0.1 --port 8000
```

`POST /repair` accepts a JSON object with a `resource` field. `GET /health`
reports whether the service is running. Set `FHIR_REPAIR_CONFIG` to the path
of your YAML file before starting the service to override its defaults.

The service has no built-in authentication. Keep it off the public internet.
Read the [deployment guide](DEPLOYMENT-COMPLIANCE.md) before using real data.
The project makes no claim of HIPAA certification.

## Benchmarks

The benchmark measures how often HAPI accepts the output and how often the
output exactly matches the resource before mutation. Those measures can
differ. For example, deleting an optional field can leave a resource valid
even though it has lost information.

The [published results](RESULTS.md) use [Corpus A](benchmark/corpus/synthea_full/).
For new runs, [Corpus B](benchmark/corpus/synthea_b/) contains 100 synthetic
resources from 21 patients and produces 418 cases across 12 mutation classes.
Both corpora were generated with [Synthea](https://github.com/synthetichealth/synthea)
and validated with [HAPI FHIR](https://hapifhir.io/).

## Project status

This is a pre-release. The examples above use the source checkout.
You can install the tagged `v0.2.0` release in a separate environment.

```bash
python -m pip install "fhir-repair @ git+https://github.com/aravpanwar/fhir-repair@v0.2.0"
```

See the [quickstart](examples/quickstart.md) for a longer walkthrough, the
[changelog](CHANGELOG.md) for changes since that release and the
[architecture guide](docs/architecture.md) for details of validation and rollback.

## License

[Apache License 2.0](LICENSE)
