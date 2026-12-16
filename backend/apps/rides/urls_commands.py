"""Routes de consultation des commandes idempotentes (/api/v1/commands/*)."""
from config.url_helpers import api_path
from apps.rides.views_commands import CommandResultView

urlpatterns = [
    api_path("<str:command_id>", CommandResultView.as_view()),
]
