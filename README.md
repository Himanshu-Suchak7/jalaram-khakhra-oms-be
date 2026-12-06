# Database Migration Instructions

Since new fields (`address` and `city`) have been added to the `Customers` table, you need to run a database migration to update your database schema.

## Alembic Migration Commands

Follow these steps in your terminal (make sure you are in the `oms backend` directory and your virtual environment is active):

1. **Generate the migration script:**
   ```powershell
   alembic revision --autogenerate -m "Add address and city to customers"
   ```

2. **Apply the migration to your database:**
   ```powershell
   alembic upgrade head
   ```

---
**Note:** Alembic uses `DIRECT_DATABASE_URL` (preferred). Your running API uses `DATABASE_URL` (in serverless, prefer the Supabase transaction pooler `:6543`).
