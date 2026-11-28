-- Run in the Athena console, workgroup "ifta-audit", database "ifta_lake".
-- Tables are created by the Glue crawler from s3://<lake>/silver/* and s3://<lake>/gold/*.

-- 1. Audit work-list: highest-risk records first.
--    why_flagged    = flag explanations: every non-INFO flag on the record, strongest first. Only DOCUMENT-origin
--                     flags add points; CONTEXT / EXTRACTION flags appear here too but score 0 (see rule_points).
--    review_context = provisional evidence shown to the auditor but worth 0 points, e.g. a receipt<->trip pairing
--                     matched on city + date only (no unit number), or an ambiguous receipt link.
SELECT record_id, record_type, summary, risk_score, risk_tier, confidence_band, action, source_file, source_ref,
       why_flagged, review_context
FROM risk_scores
ORDER BY risk_score DESC
LIMIT 20;

-- 2. Lineage drill-down: every field behind one record -> raw OCR text, reviewer value, final value, confidence
--    (replace the id with a record_id from query 1)
SELECT field, raw_text, machine_value, machine_conf, review_value, final_value, value_source, field_confidence, cell_or_bbox
FROM extraction_fields
WHERE record_id = '<record_id>'
ORDER BY field;

-- 3. Was the issue in OUR extraction or in the taxpayer's document?
SELECT category, issue_origin, severity, count(*) AS flags
FROM dq_flags
WHERE severity <> 'INFO'
GROUP BY category, issue_origin, severity
ORDER BY category, flags DESC;

-- 4. IFTA view: km and fuel by jurisdiction and month, with fuel/distance share ratio
SELECT month, jurisdiction, km, fuel_litres, round(km_share, 3) AS km_share, round(fuel_share, 3) AS fuel_share,
       round(fuel_to_distance_share_ratio, 2) AS ratio, round(fleet_l_per_100km_month, 1) AS l_per_100km
FROM jurisdiction_month
ORDER BY month, jurisdiction;

-- 5. Fuel logged with no matching receipt in the supplied evidence (scanned jurisdiction log).
--    A linked receipt with unknown litres is NULL, not 0: receipt_l is NULL for any month that has one.
SELECT date_trunc('month', CAST(trip_date AS date)) AS month,
       sum(logged_fuel_litres) AS logged_l,
       CASE WHEN sum(receipt_litres_missing_count) > 0 THEN NULL
            ELSE sum(CASE WHEN receipt_count = 0 THEN 0 ELSE receipt_litres END) END AS receipt_l,
       sum(receipt_litres_missing_count) AS receipts_with_unknown_litres,
       sum(logged_fuel_without_receipt_l) AS logged_l_without_matching_receipt
FROM trip_features
WHERE source_system = 'scanned_jurisdiction_log'
GROUP BY 1 ORDER BY 1;

-- 6. Records an auditor should check against the image before relying on them
SELECT 'trip' AS kind, trip_id AS id, source_file, source_ref, record_confidence FROM trips WHERE confidence_band <> 'HIGH'
UNION ALL
SELECT 'fuel', fuel_txn_id, source_file, source_ref, record_confidence FROM fuel_purchases WHERE confidence_band <> 'HIGH'
ORDER BY record_confidence;

-- 7. How every conflict between sources was decided
SELECT * FROM conflict_log;
