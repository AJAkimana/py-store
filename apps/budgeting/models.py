"""
Legacy budgeting, replaced by apps.budgets and removed. The app stays installed only for its
migrations, which earlier migrations of other apps depend on; its last migration drops its
tables.
"""
