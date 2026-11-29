"""Copy to fwd_runtime/config/local_deployment.py and replace the sample values."""

import os
from pathlib import Path

from fwd.adapters.senders.feishu_app_bot import AppBotDestination
from fwd.adapters.senders.feishu_real_acct import AccountProfile, ConversationTarget
from fwd.adapters.senders.feishu_webhook import WebhookEndpoint
from fwd.cli.main import Deployment
from fwd.domain.models import SenderType

# Synthetic IDs and tenant URL. Keep target aliases in sync with rules.yaml.
WEBHOOK_CHAT = "1000000000000000002"
APP_BOT_CHAT = "1000000000000000003"
REAL_ACCOUNT_CHAT = "1000000000000000004"
REAL_SENDER_ID = "2000000000000000001"
REAL_MESSENGER_URL = "https://your-tenant.feishu.cn/next/messenger/"

# An exported value can bind the endpoint here. When configured only in .env,
# the CLI binds it using FEISHU_DELIVERY_TARGET_ID and FEISHU_DELIVERY_WEBHOOK_URL.
webhook_url = os.environ.get("FEISHU_DELIVERY_WEBHOOK_URL")

deployment = Deployment(
    webhooks=(
        {("webhook_demo", ""): WebhookEndpoint(webhook_url=webhook_url)}
        if webhook_url else {}
    ),
    app_bot_destinations={
        "app_bot_demo": AppBotDestination(receive_id="oc_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"),
    },
    real_accounts={
        "real_sender_demo": AccountProfile(
            user_data_dir=Path("../profiles/feishu_sender"),
            expected_account_id=REAL_SENDER_ID,
        ),
    },
    conversations={
        ("real_account_demo", "real_sender_demo"): ConversationTarget(
            url=REAL_MESSENGER_URL,
            conversation_id=REAL_ACCOUNT_CHAT,
        ),
    },
    # Use the actual, shared chat identity. The app bot's OpenAPI receive ID
    # is configured separately above. Two aliases for the same conversation
    # must share its identity for cycle detection and deduplication.
    target_conversations={
        (SenderType.FEISHU_WEBHOOK, "webhook_demo"): WEBHOOK_CHAT,
        (SenderType.FEISHU_APP_BOT, "app_bot_demo"): APP_BOT_CHAT,
        (SenderType.FEISHU_REAL_ACCOUNT, "real_account_demo"): REAL_ACCOUNT_CHAT,
    },
)
