"""Compatibility exports for the shared ForgeCore messages module."""

from forge_core.messages import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
    MAX_TEXT_BYTES as MAX_TEXT_BYTES,
    MAX_INPUT_BYTES as MAX_INPUT_BYTES,
    MAX_IMAGES as MAX_IMAGES,
    TextBlock as TextBlock,
    ImageSource as ImageSource,
    ImageBlock as ImageBlock,
    UserInput as UserInput,
    image_block as image_block,
    normalize_input as normalize_input,
    portable_history as portable_history,
    input_text as input_text,
    build_assistant_message as build_assistant_message,
    build_tool_result_message as build_tool_result_message,
    serialize_tool_result as serialize_tool_result,
)
