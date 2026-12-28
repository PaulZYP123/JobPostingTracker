"""Run once per staging/production release using the privileged migration identity."""
import os

from databases.jobs.repository import JobRepository
from databases.subscriptions.repository import SubscriptionRepository
from databases.users.repository import UserRepository
from services.scheduler.queue_repository import QueueRepository

os.environ.pop("SCHEMA_MANAGED", None)
os.environ.pop("CRUD_SCHEMA_MANAGED", None)

UserRepository()
SubscriptionRepository()
JobRepository()
QueueRepository()
