"""Run once per staging release using the migration identity."""
import os

import django
from django.core.management import call_command

from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from discovery_queue import Operations

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
os.environ.pop("CRUD_SCHEMA_MANAGED", None)
django.setup()
UserRepository()
Operations(SubscriptionRepository().config).migrate()
call_command("migrate", interactive=False, skip_checks=True)
