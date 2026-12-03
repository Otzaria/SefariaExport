"""The exact `links` cursor shape the links export runs.

One definition, shared by the exporter (run_exports.py) and the query-plan
guard (create_critical_indexes.py), so the plan that is verified before the
export is the plan the export actually gets: a guard that explains a
different filter/projection/sort than the exporter uses proves nothing.

Kept free of Sefaria/Django/pymongo imports so both callers (and their tests)
can import it anywhere.
"""

# Every link document, unfiltered: malformed / unparsable ones are counted and
# named by the exporter, never dropped by the query.
LINKS_EXPORT_FILTER = {}

# Only the fields the export loop reads. Run 47136540548 spent ~434 s in the
# links stage while the per-row work inside its timer was ~3.5 min; the rest is
# cursor fetch + BSON decode of whole documents (5,207,747 of them). A projected
# field that a document lacks comes back missing, exactly as `link.get(...)`
# saw it before, and a present field comes back verbatim (top-level inclusion
# never reshapes the value), so every branch of the loop sees the same input.
#   _id           - named in the malformed-refs warning
#   refs          - both sides, the legacy rewrite and every warning
#   type          - the "Conection Type" column and the commentary split
#   charLevelData - the two "Char Level Data" columns
LINKS_EXPORT_PROJECTION = {
    "_id": 1,
    "refs": 1,
    "type": 1,
    "charLevelData": 1,
}

# Index-backed by `refs.0_1` (ensure_indices); create_critical_indexes.py
# refuses to export when the planner would need a blocking SORT for it.
LINKS_EXPORT_SORT = [("refs.0", 1)]


def explain_command(max_time_ms=10000) -> dict:
    """`db.command(...)` argument that explains the export cursor, plan only.

    queryPlanner verbosity never executes the query to completion. MongoDB 6
    ignores maxTimeMS inside the explained find, so the deadline sits on the
    outer explain command.
    """
    return {
        "explain": {
            "find": "links",
            "filter": dict(LINKS_EXPORT_FILTER),
            "projection": dict(LINKS_EXPORT_PROJECTION),
            "sort": {key: direction for key, direction in LINKS_EXPORT_SORT},
        },
        "verbosity": "queryPlanner",
        "maxTimeMS": max_time_ms,
    }
