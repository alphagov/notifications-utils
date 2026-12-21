import datetime
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence, Set
from contextlib import suppress
from enum import StrEnum, auto
from functools import lru_cache
from html import unescape
from os import path
from typing import Any, Literal, cast

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from jinja2 import Template as jinja2_Template
from markupsafe import Markup
from ordered_set import OrderedSet
from werkzeug.utils import cached_property

from notifications_utils import (
    ENGLISH_TO_WELSH_MONTHS,
    LETTER_MAX_PAGE_COUNT,
    MAGIC_SEQUENCE,
    SMS_CHAR_COUNT_LIMIT,
)
from notifications_utils.field import Field, Placeholder, PlainTextField
from notifications_utils.formatters import (
    add_prefix,
    add_trailing_newline,
    autolink_urls,
    escape_html,
    make_quotes_smart,
    nl2br,
    normalise_multiple_newlines,
    normalise_whitespace,
    normalise_whitespace_and_newlines,
    remove_smart_quotes_from_email_addresses,
    remove_whitespace_before_punctuation,
    replace_hyphens_with_en_dashes,
    replace_hyphens_with_non_breaking_hyphens,
    restore_svg_dashes,
    strip_leading_whitespace,
    strip_unsupported_characters,
    unlink_govuk_escaped,
)
from notifications_utils.insensitive_dict import InsensitiveDict, InsensitiveSet
from notifications_utils.markdown import (
    notify_email_markdown,
    notify_email_preheader_markdown,
    notify_letter_preview_markdown,
    notify_letter_qrcode_validator,
    notify_plain_text_email_markdown,
)
from notifications_utils.qr_code import QrCodeTooLong
from notifications_utils.recipient_validation.postal_address import PostalAddress, address_lines_1_to_7_keys
from notifications_utils.sanitise_text import SanitiseSMS
from notifications_utils.take import Take
from notifications_utils.timezones import utc_string_to_aware_gmt_datetime

template_env = Environment(
    loader=FileSystemLoader(
        path.join(
            path.dirname(path.abspath(__file__)),
            "jinja_templates",
        )
    ),
    undefined=StrictUndefined,
)


class Template(ABC):
    @property
    @abstractmethod
    def template_type(self):
        pass

    id: Any
    name: Any
    content: Any
    redact_missing_personalisation: bool

    _template: Mapping[str, Any]
    _values: Mapping[str | None, Any]

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        redact_missing_personalisation: bool = False,
    ):
        if not isinstance(template, Mapping):
            raise TypeError("Template must be a Mapping")
        if values is not None and not isinstance(values, Mapping):
            raise TypeError("Values must be a Mapping")
        if template.get("template_type") != self.template_type:
            raise TypeError(
                f"Cannot initialise {self.__class__.__name__} with {template.get('template_type')} template_type"
            )
        self.id = template.get("id", None)
        self.name = template.get("name", None)
        self.content = template["content"]
        self._template = template
        self.values = values
        self.redact_missing_personalisation = redact_missing_personalisation

    def __repr__(self) -> str:
        return f'{self.__class__.__name__}("{self.content}", {self.values})'

    @abstractmethod
    def __str__(self) -> str:
        pass

    @property
    def content_with_placeholders_filled_in(self) -> str:
        return str(
            Field(
                self.content,
                self.values,
                html="passthrough",
                redact_missing_personalisation=self.redact_missing_personalisation,
                markdown_lists=True,
            )
        ).strip()

    @property
    def values(self) -> Mapping[str | None, Any]:
        return getattr(self, "_values", {})

    @values.setter
    def values(self, new_values: Mapping[str | None, Any] | None) -> None:
        with suppress(AttributeError):
            del self._values

        if new_values:
            self._values = InsensitiveDict(new_values).as_dict_with_keys(
                cast(InsensitiveSet[str | None], self.placeholders) | iter(new_values.keys())
            )

    @property
    def placeholder_instances(self) -> tuple[Placeholder, ...]:
        return get_placeholders(self.content)

    @property
    def placeholders(self) -> InsensitiveSet[str]:
        return InsensitiveSet(placeholder.name for placeholder in self.placeholder_instances)

    def placeholder_is_only_used_conditionally(self, placeholder_name: str) -> bool:
        matching_placeholders = tuple(
            placeholder
            for placeholder in self.placeholder_instances
            if InsensitiveSet.make_key(placeholder.name) == InsensitiveSet.make_key(placeholder_name)
        )
        if not matching_placeholders:
            raise KeyError(f"(({placeholder_name})) not found in {repr(self)}")
        return all(placeholder.is_conditional() for placeholder in matching_placeholders)

    @property
    def missing_data(self) -> Sequence[str]:
        return [placeholder for placeholder in self.placeholders if self.values.get(placeholder) is None]

    @property
    def additional_data(self) -> Set[str | None]:
        return self.values.keys() - self.placeholders

    def get_raw(self, key, default=None):
        return self._template.get(key, default)

    @property
    def content_count(self) -> int:
        return len(self.content_with_placeholders_filled_in)

    def is_message_empty(self) -> bool:
        if not self.content:
            return True

        if not self.content.startswith("((") or not self.content.endswith("))"):
            # If the content doesn’t start or end with a placeholder we
            # can guarantee it’s not empty, no matter what
            # personalisation has been provided.
            return False

        return self.content_count == 0

    def is_message_too_long(self) -> bool:
        return False


class BaseSMSTemplate(Template):
    template_type: str = "sms"
    _prefix: str | None
    show_prefix: bool
    sender: Any

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        prefix: str | None = None,
        show_prefix: bool = True,
        sender: Any = None,
    ):
        self.prefix = prefix
        self.show_prefix = show_prefix
        self.sender = sender
        super().__init__(template, values)

    @property
    def values(self) -> Mapping[str | None, Any]:
        return super().values

    @values.setter
    def values(self, new_values: Mapping[str | None, Any] | None):
        # If we change the values of the template it’s possible the
        # content will have changed, so we need to reset the cached
        # count and content
        with suppress(KeyError):  # Raised if value has not yet been cached
            del self.content_count
        with suppress(KeyError):  # Raised if value has not yet been cached
            del self.unsanitised_content

        # Assigning to super().values doesn’t work here. We need to get
        # the property object instead, which has the special method
        # fset, which invokes the setter it as if we were
        # assigning to it outside this class.
        super(BaseSMSTemplate, type(self)).values.fset(self, new_values)  # type: ignore[attr-defined]

    @property
    def content_with_placeholders_filled_in(self) -> str:
        # We always call SMSMessageTemplate.__str__ regardless of
        # subclass, to avoid any HTML formatting. SMS templates differ
        # in that the content can include the service name as a prefix.
        # So historically we’ve returned the fully-formatted message,
        # rather than some plain-text represenation of the content. To
        # preserve compatibility for consumers of the API we maintain
        # that behaviour by overriding this method here.
        return SMSMessageTemplate.__str__(self)

    @property
    def prefix(self) -> str | None:
        return self._prefix if self.show_prefix else None

    @prefix.setter
    def prefix(self, value: str | None):
        self._prefix = value

    @cached_property
    def content_count(self) -> int:
        """
        Return the number of characters in the message, after sanitising the
        content.

        Encoding as `utf-16-le` (little endian) instead of `utf-16` gives us
        bytes without a preceding BOM (byte-order mark). Each code point in
        UTF-16 takes 2 bytes, so we floor divide by 2 to get the number of
        code points.

        Note: if values are not provided, this will calculate the raw length of
        the unsubstituted placeholders, for example `foo ((placeholder))` has
        a length of 19.
        """
        return len(self.content_with_placeholders_filled_in.encode("utf-16-le")) // 2

    @property
    def content_count_without_prefix(self) -> int:
        if self.prefix:
            # See docstring of `content_count` for explanation
            prefix_length = len(SanitiseSMS.encode(self.prefix).encode("utf-16-le")) // 2

            # subtract 2 extra characters to account for the colon and the space or newline,
            # added max zero in case the content is empty the __str__ methods strips the white space.
            return max((self.content_count - prefix_length - 2), 0)
        else:
            return self.content_count

    @property
    def fragment_count(self) -> int:
        if self.non_gsm_characters:
            return 1 if self.content_count <= 70 else math.ceil(float(self.content_count) / 67)

        # Extended GSM characters count as 2 characters in GSM-7
        character_count = self.content_count + self.count_extended_gsm_chars

        return 1 if character_count <= 160 else math.ceil(float(character_count) / 153)

    @property
    def count_of_characters_above_previous_fragment_boundary(self) -> int:
        if self.fragment_count == 2:
            boundary = 70 if self.non_gsm_characters else 160
        else:
            boundary = (67 if self.non_gsm_characters else 153) * (self.fragment_count - 1)

        if self.non_gsm_characters:
            return self.content_count - boundary

        return self.content_count + self.count_extended_gsm_chars - boundary

    @property
    def non_gsm_characters(self) -> Set[str]:
        """
        Returns a set of all the non-GSM characters in a text. Does not include characters that we will
        downgrade (eg ellipsis, en dash, etc). The presence of any other non-GSM characters will force
        the entire SMS to be encoded with UCS-2.
        """
        return OrderedSet(self.unsanitised_content) - SanitiseSMS.CHARACTERS_NOT_REQUIRING_UNICODE

    def is_message_too_long(self) -> bool:
        """
        Message is validated with out the prefix.
        We have decided to be lenient and let the message go over the character limit. The SMS provider will
        send messages well over our limit. There were some inconsistencies with how we were validating the
        length of a message. This should be the method used anytime we want to reject a message for being too long.
        """
        return self.content_count_without_prefix > SMS_CHAR_COUNT_LIMIT

    @property
    def count_of_characters_above_limit(self) -> int:
        return max(0, self.content_count_without_prefix - SMS_CHAR_COUNT_LIMIT)

    @property
    def count_extended_gsm_chars(self) -> int:
        return sum(map(self.unsanitised_content.count, SanitiseSMS.EXTENDED_GSM_CHARACTERS))

    def is_message_empty(self) -> bool:
        return self.content_count_without_prefix == 0

    @cached_property
    def unsanitised_content(self) -> str:
        # This is faster to call than SMSMessageTemplate.__str__ if all
        # you need to know is how many characters are in the message
        if self.values:
            values = self.values
        else:
            values = dict.fromkeys(self.placeholders, MAGIC_SEQUENCE)
        return (
            Take(PlainTextField(self.content, values, html="passthrough"))
            .then(add_prefix, self.prefix)
            .then(remove_whitespace_before_punctuation)
            .then(normalise_whitespace_and_newlines, preserve_zero_width_joiner=True)
            .then(normalise_multiple_newlines)
            .then(str.strip)
            .then(str.replace, MAGIC_SEQUENCE, "")
        )


class SMSMessageTemplate(BaseSMSTemplate):
    def __str__(self: BaseSMSTemplate) -> str:
        return SanitiseSMS.encode(self.unsanitised_content)


class SMSBodyPreviewTemplate(BaseSMSTemplate):
    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
    ):
        super().__init__(template, values, show_prefix=False)

    def __str__(self) -> str:
        return Markup(
            Take(
                Field(
                    self.content,
                    self.values,
                    html="escape",
                    redact_missing_personalisation=True,
                )
            )
            .then(remove_whitespace_before_punctuation)
            .then(SanitiseSMS.encode)
            .then(normalise_whitespace_and_newlines, preserve_zero_width_joiner=True)
            .then(normalise_multiple_newlines)
            .then(str.strip)
        )


class SMSPreviewTemplate(BaseSMSTemplate):
    jinja_template: jinja2_Template = template_env.get_template("sms_preview_template.jinja2")

    show_recipient: bool
    show_sender: bool
    downgrade_non_sms_characters: bool
    redact_missing_personalisation: bool

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        prefix: str | None = None,
        show_prefix: bool = True,
        sender: Any = None,
        show_recipient: bool = False,
        show_sender: bool = False,
        downgrade_non_sms_characters: bool = True,
        redact_missing_personalisation: bool = False,
    ):
        self.show_recipient = show_recipient
        self.show_sender = show_sender
        self.downgrade_non_sms_characters = downgrade_non_sms_characters
        super().__init__(template, values, prefix, show_prefix, sender)
        self.redact_missing_personalisation = redact_missing_personalisation

    def __str__(self) -> str:
        return Markup(
            self.jinja_template.render(
                {
                    "sender": self.sender,
                    "show_sender": self.show_sender,
                    "recipient": Field("((phone number))", self.values, with_brackets=False, html="escape"),
                    "show_recipient": self.show_recipient,
                    "body": Take(
                        Field(
                            self.content,
                            self.values,
                            html="escape",
                            redact_missing_personalisation=self.redact_missing_personalisation,
                        )
                    )
                    .then(add_prefix, escape_html(self.prefix))
                    .then(remove_whitespace_before_punctuation)
                    .then(SanitiseSMS.encode if self.downgrade_non_sms_characters else str)
                    .then(normalise_whitespace_and_newlines, preserve_zero_width_joiner=True)
                    .then(normalise_multiple_newlines)
                    .then(nl2br)
                    .then(
                        autolink_urls,
                        classes="govuk-link govuk-link--no-visited-state",
                    ),
                }
            )
        )


class BaseEmailTemplate(Template):
    template_type: str = "email"

    unsubscribe_link: str | None
    _subject: str

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        unsubscribe_link: str | None = None,
        **kwargs,
    ):
        self.unsubscribe_link = unsubscribe_link
        self._subject = template["subject"]
        super().__init__(template, values, **kwargs)

    @property
    def subject(self) -> str:
        return Markup(
            Take(
                Field(
                    self._subject,
                    self.values,
                    html="escape",
                    redact_missing_personalisation=self.redact_missing_personalisation,
                )
            )
            .then(do_nice_typography)
            .then(normalise_whitespace)
        )

    @property
    def placeholder_instances(self) -> tuple[Placeholder, ...]:
        return get_placeholders(self._subject) + super().placeholder_instances

    @property
    def content_with_unsubscribe_link(self) -> str:
        if self.unsubscribe_link:
            return f"{self.content}\n\n---\n\n[Unsubscribe from these emails]({self.unsubscribe_link})"
        return self.content

    @property
    def html_body(self) -> str:
        return (
            Take(
                Field(
                    self.content_with_unsubscribe_link,
                    self.values,
                    html="escape",
                    markdown_lists=True,
                    redact_missing_personalisation=self.redact_missing_personalisation,
                )
            )
            .then(unlink_govuk_escaped)
            .then(strip_unsupported_characters)
            .then(add_trailing_newline)
            .then(notify_email_markdown)
            .then(do_nice_typography)
        )

    @property
    def content_size_in_bytes(self) -> int:
        return len(self.content_with_placeholders_filled_in.encode("utf8"))

    def is_message_too_long(self) -> bool:
        """
        SES rejects email messages bigger than 10485760 bytes (just over 10 MB per message (after base64 encoding)):
        https://docs.aws.amazon.com/ses/latest/DeveloperGuide/quotas.html#limits-message

        Base64 is apparently wasteful because we use just 64 different values per byte, whereas a byte can represent
        256 different characters. That is, we use bytes (which are 8-bit words) as 6-bit words. There is
        a waste of 2 bits for each 8 bits of transmission data. To send three bytes of information
        (3 times 8 is 24 bits), you need to use four bytes (4 times 6 is again 24 bits). Thus the base64 version
        of a file is 4/3 larger than it might be. So we use 33% more storage than we could.
        https://lemire.me/blog/2019/01/30/what-is-the-space-overhead-of-base64-encoding/

        That brings down our max safe size to 7.5 MB == 7500000 bytes before base64 encoding

        But this is not the end! The message we send to SES is structured as follows:
        "Message": {
            'Subject': {
                'Data': subject,
            },
            'Body': {'Text': {'Data': body}, 'Html': {'Data': html_body}}
        },
        Which means that we are sending the contents of email message twice in one request: once in plain text
        and once with html tags. That means our plain text content needs to be much shorter to make sure we
        fit within the limit, especially since HTML body can be much byte-heavier than plain text body.

        Hence, we decided to put the limit at 1MB, which is equivalent of between 250 and 500 pages of text.
        That's still an extremely long email, and should be sufficient for all normal use, while at the same
        time giving us safe margin while sending the emails through Amazon SES.

        EDIT: putting size up to 2MB as GOV.UK email digests are hitting the limit.
        """
        return self.content_size_in_bytes > 2000000


class PlainTextEmailTemplate(BaseEmailTemplate):
    def __str__(self) -> str:
        return (
            Take(Field(self.content_with_unsubscribe_link, self.values, html="passthrough", markdown_lists=True))
            .then(unlink_govuk_escaped)
            .then(strip_unsupported_characters)
            .then(add_trailing_newline)
            .then(notify_plain_text_email_markdown)
            .then(do_nice_typography)
            .then(unescape)
            .then(strip_leading_whitespace)
            .then(add_trailing_newline)
        )

    @property
    def subject(self) -> str:
        return Markup(
            Take(
                Field(
                    self._subject,
                    self.values,
                    html="passthrough",
                    redact_missing_personalisation=self.redact_missing_personalisation,
                )
            )
            .then(do_nice_typography)
            .then(normalise_whitespace)
        )


class HTMLEmailTemplate(BaseEmailTemplate):
    jinja_template: jinja2_Template = template_env.get_template("email_template.jinja2")

    PREHEADER_LENGTH_IN_CHARACTERS: int = 256

    govuk_banner: bool
    complete_html: bool
    brand_logo: str | None
    brand_text: str | None
    brand_colour: str | None
    brand_banner: bool
    brand_alt_text: Any
    rebrand: bool

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        govuk_banner: bool = True,
        complete_html: bool = True,
        brand_logo: str | None = None,
        brand_text: str | None = None,
        brand_colour: str | None = None,
        brand_banner: bool = False,
        brand_alt_text=None,
        rebrand: bool = False,
        **kwargs,
    ):
        super().__init__(template, values, **kwargs)
        self.govuk_banner = govuk_banner
        self.complete_html = complete_html
        self.brand_logo = brand_logo
        self.brand_text = brand_text
        self.brand_colour = brand_colour
        self.brand_banner = brand_banner
        self.brand_alt_text = brand_alt_text
        self.rebrand = rebrand

    @property
    def preheader(self) -> str:
        return " ".join(
            Take(
                Field(
                    self.content,
                    self.values,
                    html="escape",
                    markdown_lists=True,
                )
            )
            .then(unlink_govuk_escaped)
            .then(strip_unsupported_characters)
            .then(add_trailing_newline)
            .then(notify_email_preheader_markdown)
            .then(do_nice_typography)
            .split()
        )[: self.PREHEADER_LENGTH_IN_CHARACTERS].strip()

    def __str__(self) -> str:
        return self.jinja_template.render(
            {
                "subject": self.subject,
                "body": self.html_body,
                "preheader": self.preheader,
                "govuk_banner": self.govuk_banner,
                "brand_banner": self.brand_banner,
                "complete_html": self.complete_html,
                "brand_logo": escape_html(self.brand_logo, quote=True),
                "brand_text": escape_html(self.brand_text, quote=True),
                "brand_colour": escape_html(self.brand_colour, quote=True),
                "brand_alt_text": escape_html(self.brand_alt_text, quote=True),
                "rebrand": self.rebrand,
            }
        )


class BaseLetterTemplate(Template):
    class Language(StrEnum):
        english = auto()
        welsh = auto()

    LanguageLiteral = Literal[Language.english, Language.welsh]
    LanguageType = Language | LanguageLiteral

    template_type: str = "letter"
    max_page_count: int = LETTER_MAX_PAGE_COUNT
    max_sheet_count: int = LETTER_MAX_PAGE_COUNT // 2

    address_block: str = "\n".join(f"(({line.replace('_', ' ')}))" for line in address_lines_1_to_7_keys)

    contact_block: str
    _subject: str
    _welsh_subject: str
    welsh_content: str | None
    admin_base_url: str
    logo_file_name: str | None
    language: Language
    includes_first_page: bool
    _date: datetime.date

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        contact_block: str | None = None,
        admin_base_url: str = "http://localhost:6012",
        logo_file_name: str | None = None,
        redact_missing_personalisation: bool = False,
        date: datetime.datetime | None = None,
        language: LanguageType = Language.english,
        includes_first_page: bool = True,
    ):
        self.contact_block = (contact_block or "").strip()
        self._subject = template["subject"]
        self._welsh_subject = template.get("letter_welsh_subject", "")
        self.welsh_content = template.get("letter_welsh_content", None)

        super().__init__(template, values, redact_missing_personalisation=redact_missing_personalisation)
        self.admin_base_url = admin_base_url
        self.logo_file_name = logo_file_name
        self.date = date
        self.language = self.Language(language)

        if language == self.Language.welsh:
            self.content = self.welsh_content
            self._subject = self._welsh_subject

        self.includes_first_page = includes_first_page

    @property
    def subject(self) -> str:
        return (
            Take(
                Field(
                    self._subject,
                    self.values,
                    redact_missing_personalisation=self.redact_missing_personalisation,
                    html="escape",
                )
            )
            .then(do_nice_typography)
            .then(normalise_whitespace)
        )

    @property
    def placeholder_instances(self) -> tuple[Placeholder, ...]:
        return (
            get_placeholders(self.contact_block)
            + get_placeholders(self._welsh_subject)
            + get_placeholders(self.welsh_content)
            + get_placeholders(self._subject)
            + super().placeholder_instances
        )

    @property
    def postal_address(self) -> PostalAddress:
        return PostalAddress.from_personalisation(InsensitiveDict(self.values))

    def has_qr_code_with_too_much_data(self) -> QrCodeTooLong | None:
        content = self._personalised_content if self.values else self.content
        try:
            Take(content).then(notify_letter_qrcode_validator)
        except QrCodeTooLong as e:
            return e

        return None

    @property
    def _address_block(self) -> Sequence[str]:
        if self.postal_address.has_enough_lines and not self.postal_address.has_too_many_lines:
            return self.postal_address.normalised_lines

        values = dict(self.values)

        if "address line 7" not in values and "postcode" in values:
            values["address line 7"] = values["postcode"]

        return Field(
            self.address_block,
            values,
            html="escape",
            with_brackets=False,
        ).splitlines()

    @property
    def _contact_block(self) -> str:
        return (
            Take(
                Field(
                    "\n".join(line.strip() for line in self.contact_block.split("\n")),
                    self.values,
                    redact_missing_personalisation=self.redact_missing_personalisation,
                    html="escape",
                )
            )
            .then(remove_whitespace_before_punctuation)
            .then(nl2br)
        )

    @property
    def date(self) -> str:
        month = self._date.strftime("%B")
        if self.language == "welsh":
            month = ENGLISH_TO_WELSH_MONTHS[month]
        return self._date.strftime(f"%-d {month} %Y")

    @date.setter
    def date(self, value: datetime.datetime | None):
        self._date = utc_string_to_aware_gmt_datetime(value or datetime.datetime.now(datetime.UTC)).date()

    @property
    def _personalised_content(self) -> Field:
        return Field(
            self.content,
            self.values,
            html="escape",
            markdown_lists=True,
            redact_missing_personalisation=self.redact_missing_personalisation,
        )

    @property
    def _message(self) -> str:
        return (
            Take(self._personalised_content)
            .then(add_trailing_newline)
            .then(notify_letter_preview_markdown)
            .then(do_nice_typography)
            .then(replace_hyphens_with_non_breaking_hyphens)
            .then(restore_svg_dashes)
        )


class LetterPreviewTemplate(BaseLetterTemplate):
    jinja_template: jinja2_Template = template_env.get_template("letter_pdf/preview.jinja2")

    @property
    def render_params(self) -> Mapping[str, Any]:
        return {
            "admin_base_url": self.admin_base_url,
            "logo_file_name": self.logo_file_name,
            # logo_class should only ever be None, svg or png
            "logo_class": self.logo_file_name.lower()[-3:] if self.logo_file_name else None,
            "subject": self.subject,
            "message": self._message,
            "address": self._address_block,
            "contact_block": self._contact_block,
            "date": self.date,
            "language": self.language,
            "includes_first_page": self.includes_first_page,
        }

    def __str__(self) -> str:
        return Markup(self.jinja_template.render(self.render_params))


class LetterPrintTemplate(LetterPreviewTemplate):
    jinja_template: jinja2_Template = template_env.get_template("letter_pdf/print.jinja2")

    includes_first_page: bool

    def __init__(
        self,
        template: Mapping[str, Any],
        values: Mapping[str | None, Any] | None = None,
        contact_block: str | None = None,
        admin_base_url: str = "http://localhost:6012",
        logo_file_name: str | None = None,
        redact_missing_personalisation: bool = False,
        date: datetime.datetime | None = None,
        language: BaseLetterTemplate.LanguageType = BaseLetterTemplate.Language.english,
        includes_first_page: bool = True,
    ):
        super().__init__(
            template,
            values=values,
            contact_block=contact_block,
            admin_base_url=admin_base_url,
            logo_file_name=logo_file_name,
            redact_missing_personalisation=redact_missing_personalisation,
            date=date,
            language=language,
        )
        self.includes_first_page = includes_first_page

    @property
    def render_params(self) -> Mapping[str, Any]:
        return {
            **super().render_params,
            "includes_first_page": self.includes_first_page,
        }


def do_nice_typography(value: str) -> str:
    return (
        Take(value)
        .then(remove_whitespace_before_punctuation)
        .then(make_quotes_smart)
        .then(remove_smart_quotes_from_email_addresses)
        .then(replace_hyphens_with_en_dashes)
    )


@lru_cache(maxsize=1024)
def get_placeholders(content: str) -> tuple[Placeholder, ...]:
    return Field(content).placeholder_instances
