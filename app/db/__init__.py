"""Database access: the Supabase client. Schema and RPCs live in supabase/migrations/*.sql."""

from app.db.supabase import SupabaseDep, get_supabase, reset_supabase_client

__all__ = ["SupabaseDep", "get_supabase", "reset_supabase_client"]
