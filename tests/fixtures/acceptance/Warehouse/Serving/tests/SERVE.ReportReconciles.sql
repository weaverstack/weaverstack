/*
Test ID: SERVE.ReportReconciles

Description: The Warehouse report holds exactly the customers Curated produced.

Primary key: CustomerId

Revision notes:
  - 2026-08-24 Created.
*/

-- Expected: the customers Curated holds now, read through this item's shortcut.
select CustomerId, CustomerName from [SRC].[Customer]
where row_delete_datetime = '9999-12-31 23:59:59.999999';

-- Actual: what this Warehouse materialised and reported.
select CustomerId, CustomerName from [SERVE].[Reporting];
