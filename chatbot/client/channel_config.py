from dataclasses import dataclass
from typing import List, Literal


@dataclass
class ChannelConfig:
    """Configuration for a specific channel."""
    prompt_id: str
    tools: List[str]
    response_format: Literal["streaming", "complete"]


# Channel configurations
CHANNEL_CONFIGS = {
    "web": ChannelConfig(
        prompt_id="Prompt-1",
        tools=[
            "get_knowledge_base",
            "check_lead",
            "create_enquiry_lead",
            "create_complete_lead",
            "update_lead",
            "send_email",
            "check_seat_availability"
        ],
        response_format="streaming"
    ),
    "whatsapp": ChannelConfig(
        prompt_id="Prompt-1",
        tools=[
            "get_knowledge_base",
            "check_lead",
            # No create_enquiry_lead - auto-captured from WhatsApp profile
            "create_complete_lead",
            "update_lead",
            "check_seat_availability"
            # No send_email - WhatsApp is the communication channel
        ],
        response_format="complete"
    )
}


def get_channel_config(channel: str) -> ChannelConfig:
    """
    Get configuration for a specific channel.
    Falls back to web config if channel not found.
    
    Args:
        channel: Channel identifier (web, whatsapp, etc.)
        
    Returns:
        ChannelConfig for the specified channel
    """
    return CHANNEL_CONFIGS.get(channel.lower(), CHANNEL_CONFIGS["web"])


def get_available_channels() -> List[str]:
    """Get list of all configured channels."""
    return list(CHANNEL_CONFIGS.keys())
