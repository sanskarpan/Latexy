-- Final cleanup verification for synthetic QA users from issue #2358.
-- Every predicate is limited to the synthetic ids/emails/provider resources.

\echo '--- before cleanup'
SELECT 'users' AS table_name, count(*) FROM users WHERE email LIKE 'qa-2358-%'
UNION ALL SELECT 'subscriptions', count(*) FROM subscriptions WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'payments', count(*) FROM payments WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'sessions', count(*) FROM session WHERE "userId" IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'history', count(*) FROM subscription_history WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'status_history', count(*) FROM subscription_status_history WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'webhook_events', count(*) FROM billing_webhook_events WHERE event_resource_id IN (
  'pay_0Nt3uXc2YFpuQm5YuCRE4','sub_0Nt3ua9lMajPFAlPswHzB','pay_0Nt3vHDBMzeQOj3i7Oc7H',
  'sub_0Nt3vJ20GvrfSM0av91t7','pay_0Nt3qwe55kTsLEVNO3kDw','sub_0Nt3qweKDCu1gmr6fLOWF',
  'pay_0Nt3qQn9ArcyGpjgVX0IY','sub_0Nt3qQnTYjTNQ1wMT99Yl');

BEGIN;
DELETE FROM billing_webhook_events WHERE event_resource_id IN (
  'pay_0Nt3uXc2YFpuQm5YuCRE4','sub_0Nt3ua9lMajPFAlPswHzB','pay_0Nt3vHDBMzeQOj3i7Oc7H',
  'sub_0Nt3vJ20GvrfSM0av91t7','pay_0Nt3qwe55kTsLEVNO3kDw','sub_0Nt3qweKDCu1gmr6fLOWF',
  'pay_0Nt3qQn9ArcyGpjgVX0IY','sub_0Nt3qQnTYjTNQ1wMT99Yl');
DELETE FROM session WHERE "userId" IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM subscription_history WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM subscription_status_history WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM trial_attributions WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM payments WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM subscriptions WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd');
DELETE FROM users WHERE email LIKE 'qa-2358-%';
COMMIT;

\echo '--- after cleanup'
SELECT 'users' AS table_name, count(*) FROM users WHERE email LIKE 'qa-2358-%'
UNION ALL SELECT 'subscriptions', count(*) FROM subscriptions WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'payments', count(*) FROM payments WHERE user_id::text IN (
  '3741ddba-124f-4302-bdec-5c6ceaaa48a8','992751a1-83df-401f-82d0-5bf3edeb01df',
  '811fdecf-5fa7-4c2c-8cb8-0eb3f3e512e7','ac37d52c-fded-4739-ac1d-ca08aa15151c',
  '7f9f5322-bf7e-45bc-9ecb-00df0f8abf7e','12ce523d-902e-4498-9a72-5bc1f9ce6fcd')
UNION ALL SELECT 'webhook_events', count(*) FROM billing_webhook_events WHERE event_resource_id IN (
  'pay_0Nt3uXc2YFpuQm5YuCRE4','sub_0Nt3ua9lMajPFAlPswHzB','pay_0Nt3vHDBMzeQOj3i7Oc7H',
  'sub_0Nt3vJ20GvrfSM0av91t7','pay_0Nt3qwe55kTsLEVNO3kDw','sub_0Nt3qweKDCu1gmr6fLOWF',
  'pay_0Nt3qQn9ArcyGpjgVX0IY','sub_0Nt3qQnTYjTNQ1wMT99Yl');
