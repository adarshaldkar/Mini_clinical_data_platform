# Problem 3 · Healthcare — Mini Clinical Data Platform

> **Source:** `problem_statement/Dumroo-Hackathon-3-Clinical-Data-Platform.pdf`
> **Event:** Dumroo Hackathon 2026 · Real problems. Real code. Real impact.
> **Schedule:** Starts 27 Dec 2026, 7:00 PM IST · Ends 28 Dec 2026, 7:00 PM IST · 24 hours

---

## The Challenge

Build a pipeline that turns raw patient records into one clean, private dataset that researchers can query. Show it answering this question:

> **How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?**

### Exact Query Definitions

- Type 2 diabetes appears in the data simply as **“Diabetes”**, SNOMED code `44054006`.
- Count a diagnosis from **any date**.
- The **first metformin date** is the earliest `START` date of any metformin row.
- Count an HbA1c test **only if it was taken on a later day than that** (use the calendar dates as written in the files).
- HbA1c is LOINC code `4548-4`, measured in `%`.

---

## Get the Data

Everyone uses the same four CSV files. All patients are synthetic.

1. Download the data (a 45 MB zip). No account is needed: [SharePoint direct download](https://dumrooai-my.sharepoint.com/:u:/g/personal/azizul_dumroo_ai/IQCNlCU_IShTT6RMLz9yHqSAAeS2A_P9ysTUT9b8mRa91F0?e=d6IsPb)
2. Unzip it. You get a `coherent-clinical-data-csv` folder of about 340 MB with these files:

| File | Rows | What it holds |
| --- | ---: | --- |
| `patients.csv` | 3,539 | One row per patient: name, birth date, address, ID numbers and more |
| `conditions.csv` | 35,874 | Diagnoses with SNOMED codes, start and stop dates |
| `medications.csv` | 371,210 | Prescriptions with RxNorm codes, drug names, start and stop times |
| `observations.csv` | 1,480,409 | Lab results and measurements with LOINC codes, values and units |

- **How the files connect:** `PATIENT` in the other three files matches `Id` in `patients.csv`.
- **Look closely before you build.** Some files store dates and others store full timestamps. Some rows are repeated and some fields are blank. Decide how to handle each case and tell us why.
- **Make it reusable.** Your pipeline must accept the data folder as an option, with no patient IDs or answers written into the code. We may also run it on another folder with the same layout and different patients.

> **Data source:** [Coherent Data Set, MITRE](https://registry.opendata.aws/synthea-coherent-data/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This download contains four CSV files only.

---

## What to Build

**Tools:** Any programming language, database, AI model, or framework.

### Core Requirements

1. **Ingestion.** Load all four files into one store. Record every row you reject or remove, with the reason, instead of silently dropping it.
2. **Normalization.** Use one date format, generic drug names, and one unit per lab test. Handle repeated rows and blank values, and check that every record belongs to a known patient. Explain your rules and report how many rows each one affected.
3. **Privacy.** Replace names, addresses, and all ID numbers, including patient IDs, with stable made-up IDs. No identifying detail may appear in any output.
4. **Query API.** Count patients by diagnosis, lab value, or drug without showing individual records. Refuse counts under 10, and explain in writing how you would handle several queries that together reveal one person. You don’t need to code that part.

### Break Your Own Pipeline

Add at least **three bad inputs** of your own, such as:
- A lab result in the wrong unit
- An impossible date
- A record for an unknown patient
- A query built to single out one patient

Show how your pipeline responds to each.

### Optional Bonuses

- **Date shifting.** Shift all of a patient’s dates by the same amount across all four files. Your answer to the research question should not change.
- **One feature of your own.** Include something we didn’t ask for, and explain where the idea came from.
- Bonuses add no points, but they can help judges choose between close entries.

---

## What to Submit

- Working code with setup instructions. **One command** should run the pipeline on any folder with the same layout. **Don’t upload the data.**
- A short demo answering the research question and showing the bad input tests
- **One page** covering:
  - Your design
  - Its limits
  - What you left out and why
  - Your **AI log**: what you used AI for, what it got wrong, and what you changed or rejected

---

## Judging Rubric (100 Points)

| Category | Points |
| --- | :---: |
| Data correctness, from ingestion to query results | 25 |
| Privacy and safety, including the bad input tests | 25 |
| Code quality | 20 |
| Original thinking in your design, with or without the bonuses | 15 |
| Demo and explanation, including the AI log | 15 |
| **Total** | **100** |

> **Final round:** Finalists will explain their code, answer a new research question and make a small change during a 15-minute live call.

---

## Rules

- AI tools are allowed.
- Use only the data above and test data you create from it. Never use real patient data.
- Never include passwords or API keys in your submission.
