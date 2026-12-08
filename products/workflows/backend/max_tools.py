import re
import json
from typing import Any, Optional

from langchain_community.document_loaders import WebBaseLoader
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from products.messaging.backend.facade.api import InvalidEmailDocument, render_email_document

from ee.hogai.chat_agent.schema_generator.parsers import PydanticOutputParserException
from ee.hogai.llm import MaxChatOpenAI
from ee.hogai.tool import MaxTool


class CreateTemplateArgs(BaseModel):
    instructions: str = Field(description="The instructions for what template to create. This can include a URL.")


class EmailContent(BaseModel):
    html: str
    text: str
    design: dict[str, Any]
    subject: str


class ContentModel(BaseModel):
    email: EmailContent
    templating: str


class TemplateOutput(BaseModel):
    name: str
    description: Optional[str] = ""
    content: ContentModel


class DraftEmail(BaseModel):
    subject: str
    doc: dict[str, Any]


class DraftContent(BaseModel):
    email: DraftEmail
    templating: str = "liquid"


class DraftTemplate(BaseModel):
    name: str
    description: Optional[str] = ""
    content: DraftContent


EMAIL_DOCUMENT_GUIDE = """
"doc" is a TipTap JSON document: {"type": "doc", "attrs": {"page": {...}}, "content": [blocks]}.
Page style keys in attrs.page (all optional): previewText, backgroundColor, bodyBackgroundColor, bodyWidth (px),
bodyPadding ({top, right, bottom, left} px), bodyBorderRadius, fontFamily, textColor, fontSize, lineHeight (percent),
linkColor, h1Size, h2Size, h3Size, buttonBackgroundColor, buttonTextColor, buttonBorderRadius.
Block types: paragraph and heading (attrs.level 1-3) hold inline content; bulletList/orderedList hold listItem blocks
that hold paragraphs; blockquote; horizontalRule; emailButton (attrs.href, label as inline text); emailImage (attrs.src
https url, alt, href); emailSpacer (attrs.height px); emailHtml (attrs.html, only for markup the other blocks can't do);
emailColumns holds two or more emailColumn blocks (attrs.ratio) that hold blocks; emailSection holds blocks in a
colored box.
Inline content: {"type": "text", "text": "...", "marks": [...]}, {"type": "hardBreak"}, and
{"type": "variable", "attrs": {"expression": "person.properties.first_name", "fallback": "there"}}.
Marks: bold, italic, underline, strike, code, link (attrs.href), textStyle (attrs.color, fontSize, fontFamily, fontWeight).
Any block can have attrs.emailStyle with: color, backgroundColor, fontSize, fontWeight, lineHeight (percent),
textAlign (left, center, right), padding ({top, right, bottom, left} px), borderRadius, borderWidth, borderColor,
width (px, images), buttonWidth (percent, buttons).
Liquid works anywhere in text and links. Marketing emails end with a link to {{ unsubscribe_url }}.
"""


class CreateMessageTemplateTool(MaxTool):
    name: str = "create_message_template"
    description: str = "Create an email/message template in the workflows messaging library from the user's instructions, optionally fetching a URL to match their branding and content."
    args_schema: type[BaseModel] = CreateTemplateArgs

    def _run_impl(self, instructions: str) -> tuple[str, str]:
        url_match = re.search(r"https" r"?://\S+", instructions)
        url = url_match.group(0) if url_match else None

        system_content = (
            """
You are an expert at writing marketing copy and designing branded email templates.
The user will provide instructions for a message template.
You should generate a JSON object with the template details.
The JSON object should have the following keys: "name", "description", and "content".
The "content" field should be a JSON object with two keys: "email" and "templating".
The "email" field should be a JSON object with "subject" and "doc" keys, where "doc" is the email in PostHog's email
editor format described below.
The "templating" field should be set to "liquid".
Return ONLY the JSON object. Do not add any other text or explanation.
"""
            + EMAIL_DOCUMENT_GUIDE
        )
        user_content = f"Create a template for these instructions: {instructions}"
        messages: list[SystemMessage | HumanMessage] = [SystemMessage(content=system_content)]

        if url:
            try:
                loader = WebBaseLoader(url)
                docs = loader.load()
                page_content = " ".join([doc.page_content for doc in docs])
                # Truncate to avoid excessive length
                page_content = page_content[:10000]

                user_content_with_context = f"""
Here is the content from the URL {url}:
---
{page_content}
---
Now, create a template for these instructions: {instructions}
"""
                messages.append(HumanMessage(content=user_content_with_context))
            except Exception:
                # If fetching fails, just use the original instructions
                messages.append(HumanMessage(content=user_content))
        else:
            messages.append(HumanMessage(content=user_content))

        final_error: Optional[Exception] = None
        parsed_result = None
        for _ in range(3):
            try:
                result = self._model.invoke(messages)
                parsed_result = self._parse_output(result.content)
                break
            except PydanticOutputParserException as e:
                # The failed draft can carry text from the fetched page, so only the reason goes back, as a user turn.
                messages.append(
                    HumanMessage(
                        content=f"That template was invalid: {e.validation_message[:500]}. Return a corrected template."
                    )
                )
                final_error = e
        else:
            if final_error is not None:
                # The failed draft is in the error's message, and a raised tool error goes to logs and error tracking.
                raise PydanticOutputParserException(
                    llm_output="", validation_message="The model did not return a valid template."
                ) from None

        if parsed_result is None:
            raise PydanticOutputParserException(
                llm_output=result.content, validation_message="The model did not return a valid template."
            )

        template_json = json.dumps(parsed_result.model_dump(), indent=2)
        return f"```json\n{template_json}\n```", template_json

    @property
    def _model(self):
        return MaxChatOpenAI(
            model="gpt-4.1",
            temperature=0.3,
            disable_streaming=True,
            user=self._user,
            team=self._team,
            billable=True,
            inject_context=False,
        )

    def _parse_output(self, output: str) -> TemplateOutput:
        draft = self._parse_draft(output)
        try:
            rendered = render_email_document(draft.content.email.doc, team_id=self._team.id)
        except InvalidEmailDocument as e:
            raise PydanticOutputParserException(
                llm_output=output, validation_message=f"The email document is invalid: {e}"
            )
        return TemplateOutput(
            name=draft.name,
            description=draft.description,
            content=ContentModel(
                email=EmailContent(
                    html=rendered.html, text=rendered.text, design=rendered.design, subject=draft.content.email.subject
                ),
                templating=draft.content.templating,
            ),
        )

    def _parse_draft(self, output: str) -> DraftTemplate:
        match = re.search(r"<template>(.*?)</template>", output, re.DOTALL)
        if not match:
            json_str = re.sub(
                r"^\s*```json\s*\n(.*?)\n\s*```\s*$", r"\1", output, flags=re.DOTALL | re.MULTILINE
            ).strip()
        else:
            json_str = match.group(1).strip()

        if not json_str:
            raise PydanticOutputParserException(
                llm_output=output, validation_message="The model returned an empty template response."
            )

        try:
            template = json.loads(json_str)
        except json.JSONDecodeError as e:
            raise PydanticOutputParserException(
                llm_output=json_str, validation_message=f"The template JSON failed to parse: {str(e)}"
            )

        try:
            return DraftTemplate(**template)
        except ValueError as e:
            raise PydanticOutputParserException(llm_output=json_str, validation_message=str(e))
