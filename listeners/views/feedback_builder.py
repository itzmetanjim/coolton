from slack_sdk.models.blocks import (
    Block,
    ContextActionsBlock,
    ContextBlock,
    FeedbackButtonObject,
    FeedbackButtonsElement,
    MarkdownTextObject,
)


def build_feedback_blocks(footer: str = "", tip: str = "") -> list[Block]:
    """Build feedback blocks with thumbs up/down buttons, preceded by a small
    `footer` line (e.g. "_done in 12.3s_") and a usage `tip` under it (agent.usage_tips)
    when they're given."""
    footer_blocks: list[Block] = [
        ContextBlock(elements=[MarkdownTextObject(text=line)]) for line in (footer, tip) if line
    ]
    return [
        *footer_blocks,
        ContextActionsBlock(
            elements=[
                FeedbackButtonsElement(
                    action_id="feedback",
                    positive_button=FeedbackButtonObject(
                        text="Good Response",
                        accessibility_label="Submit positive feedback on this response",
                        value="good-feedback",
                    ),
                    negative_button=FeedbackButtonObject(
                        text="Bad Response",
                        accessibility_label="Submit negative feedback on this response",
                        value="bad-feedback",
                    ),
                )
            ]
        )
    ]
