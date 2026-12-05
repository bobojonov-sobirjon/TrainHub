-- Trainer PRO pricing: 399 ₽/month, 3990 ₽/year (~2 months free).
UPDATE subscription_plans
SET price_amount = 399, discount_pct = 0
WHERE code IN ('trainer_pro_month', 'client_pro_month') OR (period = 'month' AND code LIKE '%pro%');

UPDATE subscription_plans
SET price_amount = 3990, discount_pct = 17
WHERE code IN ('trainer_pro_year', 'client_pro_year') OR (period = 'year' AND code LIKE '%pro%');
