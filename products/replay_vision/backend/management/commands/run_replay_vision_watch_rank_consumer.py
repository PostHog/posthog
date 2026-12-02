from products.replay_vision.backend.management.commands.run_replay_vision_highlight_rank_consumer import (
    Command as HighlightRankConsumerCommand,
)


# Kept until the deployment config starts the consumer as run_replay_vision_highlight_rank_consumer.
class Command(HighlightRankConsumerCommand):
    pass
