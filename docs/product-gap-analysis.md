# ClinGuard: product gap analysis

## What the project already does

ClinGuard ingests four synthetic clinical CSVs, accounts for rejected and duplicate records, pseudonymizes identifiers, exposes aggregate cohorts with a minimum disclosure threshold, and reports the required cohort count. Its evidence manifest and validation lab make the data handling inspectable. These are meaningful engineering features, but most are presented as technical infrastructure rather than as a researcher's workflow.

## Comparison with established tools

- [OHDSI ATLAS](https://www.ohdsi.org/web/wiki/documentation%3Asoftware%3Aatlas%3Acohorts) supports reusable cohort definitions, concept sets, entry and exit criteria, and time windows. ClinGuard's current query builder supports a narrower conjunction of diagnosis, one drug, one laboratory criterion and a small set of timing rules; it is not an ATLAS replacement.
- [i2b2](https://i2b2.nich.net/features/) offers term browsing, Boolean query construction and aggregate results. ClinGuard has a disclosure threshold and a warning heuristic, but no equivalent complete access governance or formal protection against repeated-query inference.
- [OHDSI's clinical validity guidance](https://ohdsi.github.io/TheBookOfOhdsi/ClinicalValidity.html) emphasizes evaluating how cohort definitions perform against suitable reference standards. A matching count alone does not establish clinical validity or generalizability.

## Most important gaps

1. **Researcher experience:** The original application is a form, not a conversational assistant. The question input is a limited deterministic interpreter, not a general AI chatbot: it recognizes the exact official question, single-diagnosis and single-drug questions, a supported diagnosis-and-drug pattern, and explicit lab-code threshold questions. It asks users to review filters and rejects unsupported questions. It does not interpret arbitrary language or preserve conversational context.
2. **Answer explanation:** The result and technical execution trace are available, but the user needs a concise explanation of inclusion rules, missingness, excluded records and uncertainty in everyday language. Any intermediate counts must pass disclosure review; totals can leak small differences.
3. **Clinical coverage:** The latest snapshot reports 369 unmapped medication rows, 175 medication code/description conflicts, and five mixed-unit lab codes. The required HbA1c unit is controlled, but not every lab has a verified canonical unit.
4. **Complex questions:** There is no general support for grouped AND/OR criteria, exclusions, multiple medications or labs, date windows, or cohort exit logic. Unsupported questions must not silently degrade to simpler queries.
5. **Privacy governance:** The session differencing detector warns; it does not enforce a comprehensive protection policy. Authentication, durable auditing, rate limits and formal privacy accounting are outside the current prototype.
6. **Evidence and usability:** The project needs a polished end-to-end demonstration, current docs, and clear communication that data are synthetic and results are for research feasibility rather than clinical decisions. The large ETL module is also a maintainability risk.

## Recommended 24-hour differentiator

Build a **research-question-to-evidence** experience around a small, explicitly supported set of questions:

1. User enters a question, then reviews an editable structured interpretation with explicit clinical codes, units, age and timing.
2. The system asks for clarification or refuses unsupported logic; it never sends unrestricted model-generated SQL to DuckDB.
3. It runs only after confirmation, through the existing typed API and disclosure gate.
4. The result includes a plain-language definition, snapshot/policy versions, applicable data-quality limitations and a reproducible evidence record. Suppress intermediate values or comparisons that could reveal a small cohort.
5. Demonstrate an adversarial input, an ambiguous question and an alternate dataset alongside the official answer.

This is a product direction, not a claim that these features are all implemented. An actual general natural-language assistant would need a model/provider decision, evaluation cases, robust error handling and clinical safety review; it should not be marketed as one until those exist.

## Verification to finish

- Repeat browser tests for every supported question pattern, altered thresholds, negation, multiple conditions, unsupported time windows, validation errors, suppression, and backend unavailability.
- Expand automated frontend tests for interpretation and stale-state handling, including `5.7` versus `57`.
- Verify date shifting on the entire official dataset and compare exact membership internally without exposing individual identifiers.
- Review packaging and record a real demo. Do not include raw data, private snapshots, secrets or logs.
