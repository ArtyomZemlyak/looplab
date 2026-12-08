"""Single-statement graph reads and FTS5 search over ACL-filtered rows."""

_VISIBLE = """
    SELECT e.rowid AS rowid, e.*, r.payload_json, r.validity
    FROM entities AS e
    JOIN entity_revisions AS r
      ON (r.namespace_id, r.entity_id, r.rev) = (e.namespace_id, e.entity_id, e.current_rev)
    WHERE e.namespace_id = :namespace AND r.validity = 'ACTIVE'
      AND EXISTS (
          SELECT 1 FROM acl_grants AS a
          WHERE a.namespace_id = e.namespace_id AND a.acl_policy_id = e.acl_policy_id
            AND a.permission = 'read' AND :principal GLOB a.principal_pattern
      )
"""

_VISIBLE_EDGES = """
    SELECT e.* FROM edges AS e JOIN entity_revisions AS src_rev
        ON (src_rev.namespace_id, src_rev.entity_id, src_rev.rev) = (e.namespace_id, e.source_id, e.source_rev)
      JOIN entity_revisions AS dst_rev
        ON (dst_rev.namespace_id, dst_rev.entity_id, dst_rev.rev) = (e.namespace_id, e.target_id, e.target_rev)
    WHERE e.namespace_id = :namespace AND e.validity = 'ACTIVE'
      AND e.source_id IN (SELECT entity_id FROM visible)
      AND e.target_id IN (SELECT entity_id FROM visible)
      AND src_rev.validity IN ('ACTIVE', 'SUPERSEDED') AND dst_rev.validity IN ('ACTIVE', 'SUPERSEDED')
      AND NOT EXISTS (
        SELECT 1 FROM edge_evidence AS binding WHERE binding.namespace_id = e.namespace_id
          AND binding.edge_id = e.edge_id AND NOT EXISTS (
            SELECT 1 FROM visible AS v JOIN entity_revisions AS r
              ON (r.namespace_id, r.entity_id) = (v.namespace_id, v.entity_id)
            WHERE v.entity_id = binding.evidence_entity_id AND r.rev = binding.evidence_rev
              AND r.validity IN ('ACTIVE', 'SUPERSEDED')
          )
    )
"""
# Bound references use the same materialized visibility set as edge expansion.
# Opaque external evidence references are carried by their containing entity.
_OCCURRENCE_VISIBLE = """
    NOT EXISTS (
        SELECT 1 FROM entities AS subject
        WHERE subject.namespace_id = v.namespace_id
          AND subject.entity_id IN (p.study_id, p.attempt_id, p.experiment_id, p.evidence_ref)
          AND subject.entity_id NOT IN (SELECT entity_id FROM visible)
    )
"""
_EDGE_JSON = """
    json_group_array(json_object(
        'namespace_id', namespace_id, 'edge_id', edge_id, 'edge_type_id', edge_type_id,
        'source_id', source_id, 'source_rev', source_rev, 'target_id', target_id,
        'target_rev', target_rev, 'validity', validity, 'assertion', json(assertion_json)
    ))
"""
_DOMAIN_FILTER = f"""
    (:domains = '[]' OR EXISTS (
        SELECT 1 FROM domain_memberships AS m WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id)
          AND m.domain_id IN (SELECT value FROM json_each(:domains))
    ) OR EXISTS (
        SELECT 1 FROM problem_occurrences AS p WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
          AND p.domain_id IN (SELECT value FROM json_each(:domains)) AND {_OCCURRENCE_VISIBLE}
    ))
"""
_GRAPH_COLUMNS = f"""
    (SELECT json_group_array(domain_id) FROM (
        SELECT domain_id FROM domain_memberships AS m
        WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id)
          AND (:domains = '[]' OR domain_id IN (SELECT value FROM json_each(:domains)))
        ORDER BY domain_id
    )) AS graph_domains,
    (SELECT json_group_array(json_object('study_id', study_id, 'role', role)) FROM (
        SELECT study_id, role FROM study_memberships AS m
        WHERE (m.namespace_id, m.entity_id) = (v.namespace_id, v.entity_id) ORDER BY study_id, role
    )) AS graph_studies,
    (SELECT json_group_array(json_object('alias_text', alias_text, 'language', language, 'scope_ref', scope_ref))
     FROM (
        SELECT alias_text, language, scope_ref FROM concept_aliases AS a
        WHERE (a.namespace_id, a.concept_id) = (v.namespace_id, v.entity_id) AND a.validity = 'ACTIVE'
        ORDER BY alias_text, language
    )) AS graph_aliases,
    (SELECT json_group_object(field.key, json((
        SELECT json_group_array(ref.value) FROM json_each(field.value) AS ref WHERE ref.type = 'text' AND (
            ref.value IN (SELECT entity_id FROM visible) OR (field.key = 'evidence_refs' AND NOT EXISTS (
                SELECT 1 FROM entities AS subject WHERE subject.namespace_id = v.namespace_id
                  AND subject.entity_id = ref.value
            ))
        )
    ))) FROM json_each(v.payload_json) AS field
    WHERE field.type = 'array' AND field.key IN ('question_ids', 'problem_ids', 'concept_ids', 'evidence_refs'))
    AS graph_refs,
    CASE WHEN v.type_id = 'Problem' THEN (SELECT json_group_array(json_object(
        'occurrence_id', occurrence_id, 'namespace_id', namespace_id, 'problem_id', problem_id, 'study_id', study_id,
        'domain_id', domain_id, 'attempt_id', attempt_id, 'experiment_id', experiment_id,
        'dataset_release', dataset_release, 'evidence_ref', evidence_ref, 'state', state
    )) FROM (
        SELECT p.* FROM problem_occurrences AS p WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
          AND (:domains = '[]' OR p.domain_id IN (SELECT value FROM json_each(:domains)))
          AND {_OCCURRENCE_VISIBLE} ORDER BY p.occurrence_id
    )) END AS graph_occurrences
"""

CROSS_DOMAIN_QUERY = f"""
WITH visible AS MATERIALIZED ({_VISIBLE}),
concepts AS (
    SELECT entity_id FROM visible WHERE type_id = 'Concept'
      AND (entity_id = :slug OR json_extract(payload_json, '$.slug') = :slug)
),
linked AS MATERIALIZED (
    {_VISIBLE_EDGES}
      AND e.edge_type_id = 'instantiates_concept' AND e.target_id IN (SELECT entity_id FROM concepts)
),
related(entity_id) AS (
    SELECT source_id FROM linked
    UNION
    SELECT p.problem_id FROM linked AS link
    JOIN problem_occurrences AS p
      ON (p.namespace_id, p.experiment_id) = (link.namespace_id, link.source_id)
    JOIN visible AS v ON v.entity_id = p.problem_id
    WHERE p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
      AND link.source_id IN (SELECT entity_id FROM visible WHERE type_id = 'Experiment')
      AND (:domains = '[]' OR p.domain_id IN (SELECT value FROM json_each(:domains)))
      AND {_OCCURRENCE_VISIBLE}
),
selected AS MATERIALIZED (
    SELECT v.* FROM related JOIN visible AS v USING (entity_id)
    WHERE (
        v.type_id IN ('Experiment', 'Lesson') OR EXISTS (
            SELECT 1 FROM problems AS p
            WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
              AND p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
        )
    ) AND {_DOMAIN_FILTER}
    ORDER BY v.entity_id LIMIT :count OFFSET :offset
)
SELECT v.*, {_GRAPH_COLUMNS},
    CASE WHEN row_number() OVER (ORDER BY v.entity_id) = 1 THEN (
        SELECT {_EDGE_JSON} FROM (
            SELECT * FROM linked
            WHERE source_id IN (SELECT entity_id FROM selected ORDER BY entity_id LIMIT :limit)
            ORDER BY edge_id
        )
    ) END AS graph_edges
FROM selected AS v ORDER BY v.entity_id
"""

GRAPH_QUERY = f"""
WITH visible AS MATERIALIZED ({_VISIBLE}),
visible_edges AS MATERIALIZED ({_VISIBLE_EDGES}),
neighborhood(entity_id) AS (
    SELECT entity_id FROM visible WHERE entity_id = :anchor
    UNION SELECT source_id FROM visible_edges WHERE target_id = :anchor
    UNION SELECT target_id FROM visible_edges WHERE source_id = :anchor
),
selected AS MATERIALIZED (
    SELECT v.* FROM visible AS v
    WHERE (:anchor IS NULL OR v.entity_id IN neighborhood)
      AND (:types = '[]' OR v.type_id IN (SELECT value FROM json_each(:types)))
      AND (:proven = 0 OR EXISTS (
          SELECT 1 FROM problems AS p
          WHERE (p.namespace_id, p.problem_id) = (v.namespace_id, v.entity_id)
          AND p.state IN ('PROVEN', 'PARTIALLY_MITIGATED')
      ))
      AND {_DOMAIN_FILTER}
    ORDER BY v.entity_id LIMIT :count OFFSET :offset
)
SELECT v.*, {_GRAPH_COLUMNS},
    CASE WHEN row_number() OVER (ORDER BY v.entity_id) = 1 THEN (
        SELECT {_EDGE_JSON}
        FROM (
            SELECT * FROM visible_edges
            WHERE (:anchor IS NULL OR source_id = :anchor OR target_id = :anchor)
              AND EXISTS (
                  SELECT 1 FROM (
                      SELECT entity_id FROM selected ORDER BY entity_id LIMIT :limit
                  ) AS page WHERE page.entity_id IN (source_id, target_id)
              )
            ORDER BY edge_id
        )
    ) END AS graph_edges
FROM selected AS v ORDER BY v.entity_id
"""

SEARCH_CORPUS = f"""
WITH visible AS MATERIALIZED ({_VISIBLE})
INSERT INTO temp.authorized_fts(rowid, title, body, cues)
SELECT v.rowid, f.title, f.body, f.memora_cues || ' ' || COALESCE((
    SELECT group_concat(alias_text, ' ') FROM (
        SELECT alias_text FROM concept_aliases AS a
        WHERE a.namespace_id = v.namespace_id AND a.concept_id = v.entity_id
          AND a.validity = 'ACTIVE' ORDER BY alias_text, language
    )
), '')
FROM visible AS v JOIN main.entities_fts AS f ON f.rowid = v.rowid
WHERE {_DOMAIN_FILTER}
"""

SEARCH_QUERY = """
SELECT e.entity_id, e.type_id, e.canonical_title, e.namespace_id,
       -bm25(authorized_fts, 3.0, 1.0, 1.0) AS score,
       snippet(authorized_fts, -1, '[', ']', ' … ', 24) AS snippet
FROM temp.authorized_fts JOIN entities AS e ON e.rowid = authorized_fts.rowid
WHERE authorized_fts MATCH ?
ORDER BY score DESC, e.entity_id LIMIT ? OFFSET ?
"""
