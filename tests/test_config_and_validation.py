from __future__ import annotations

import json

import pytest

from tests.support import API_KEY, BASE_URL, BODY, DEVICE_ID, MESSAGE_ID, PHONE
from txtflow_cli.config import TxtFlowConfig, load_config
from txtflow_cli.errors import ConfigError, ValidationError
from txtflow_cli.validation import (
    build_send_request,
    normalize_phone_number,
    parse_metadata_options,
    validate_body,
    validate_device_id,
    validate_idempotency_key,
    validate_message_id,
    validate_metadata,
    validate_positive_seconds,
    validate_wait_interval,
    validate_wait_timeout,
)


class TestConfig:
    def test_load_config_from_env_strips_trailing_slash(self) -> None:
        config = load_config(
            {
                "TXTFLOW_BASE_URL": f" {BASE_URL}/ ",
                "TXTFLOW_API_KEY": f" {API_KEY} ",
            }
        )
        assert config.base_url == BASE_URL
        assert config.api_key == API_KEY
        assert config.timeout_seconds == 15.0

    def test_missing_both_names_both_variables(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load_config({})
        message = str(excinfo.value)
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" in message
        assert "Missing required configuration" in message

    def test_missing_only_api_key(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load_config({"TXTFLOW_BASE_URL": BASE_URL})
        message = str(excinfo.value)
        assert "TXTFLOW_API_KEY" in message
        assert "TXTFLOW_BASE_URL" not in message

    def test_missing_only_base_url(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load_config({"TXTFLOW_API_KEY": API_KEY})
        message = str(excinfo.value)
        assert "TXTFLOW_BASE_URL" in message
        assert "TXTFLOW_API_KEY" not in message
        assert API_KEY not in message

    @pytest.mark.parametrize(
        "base_url",
        [
            "ftp://txtflow.test",
            "txtflow.test",
            "https://",
            "https://user:secret@txtflow.test",
            "https://txtflow.test?x=1",
            "https://txtflow.test#frag",
            "https://txtflow.test?",
            "https://txtflow.test#",
            "https://txtflow.test/path?",
            "https://txtflow.test/path#",
            "http://127.0.0.1:8000?",
            "http://localhost:8000#",
            "https://txt flow.test",
            "http://[::1",
            "https://127.0.0.1:bad",
            "https://example.com:abc",
            "https://example.com:0",
            "https://example.com:65536",
            "https://bad_host.test",
            "https://-bad.test",
        ],
    )
    def test_invalid_base_urls_rejected(self, base_url: str) -> None:
        with pytest.raises(ConfigError):
            TxtFlowConfig(base_url=base_url, api_key=API_KEY)
        with pytest.raises(ConfigError):
            load_config({"TXTFLOW_BASE_URL": base_url, "TXTFLOW_API_KEY": API_KEY})

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://txtflow.test",
            "http://example.com:8080",
            "http://192.168.1.20:8000",
        ],
    )
    def test_remote_plain_http_rejected_without_override(self, base_url: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load_config(
                {
                    "TXTFLOW_BASE_URL": base_url,
                    "TXTFLOW_API_KEY": API_KEY,
                }
            )
        assert "TXTFLOW_ALLOW_INSECURE_HTTP" in str(excinfo.value)

    def test_remote_plain_http_allowed_only_with_explicit_override(self) -> None:
        config = load_config(
            {
                "TXTFLOW_BASE_URL": "http://txtflow.test",
                "TXTFLOW_API_KEY": API_KEY,
                "TXTFLOW_ALLOW_INSECURE_HTTP": "1",
            }
        )
        assert config.base_url == "http://txtflow.test"
        assert config.allow_insecure_http is True

        config_direct = TxtFlowConfig(
            base_url="http://txtflow.test",
            api_key=API_KEY,
            allow_insecure_http=True,
        )
        assert config_direct.allow_insecure_http is True

        for value in ("0", "true", "", "yes"):
            with pytest.raises(ConfigError):
                load_config(
                    {
                        "TXTFLOW_BASE_URL": "http://txtflow.test",
                        "TXTFLOW_API_KEY": API_KEY,
                        "TXTFLOW_ALLOW_INSECURE_HTTP": value,
                    }
                )

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://[::1]:8000",
            "http://LOCALHOST:8000/",
        ],
    )
    def test_loopback_plain_http_allowed(self, base_url: str) -> None:
        config = load_config({"TXTFLOW_BASE_URL": base_url, "TXTFLOW_API_KEY": API_KEY})
        assert config.base_url == base_url.rstrip("/")

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
    def test_read_only_truthy_values(self, value: str) -> None:
        config = load_config(
            {
                "TXTFLOW_BASE_URL": BASE_URL,
                "TXTFLOW_API_KEY": API_KEY,
                "TXTFLOW_READ_ONLY": value,
            }
        )
        assert config.read_only is True

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "OFF", "  "])
    def test_read_only_falsy_values(self, value: str) -> None:
        config = load_config(
            {
                "TXTFLOW_BASE_URL": BASE_URL,
                "TXTFLOW_API_KEY": API_KEY,
                "TXTFLOW_READ_ONLY": value,
            }
        )
        assert config.read_only is False

    def test_read_only_defaults_false_and_invalid_value_rejected(self) -> None:
        assert (
            load_config({"TXTFLOW_BASE_URL": BASE_URL, "TXTFLOW_API_KEY": API_KEY}).read_only
            is False
        )
        with pytest.raises(ConfigError, match="TXTFLOW_READ_ONLY"):
            load_config(
                {
                    "TXTFLOW_BASE_URL": BASE_URL,
                    "TXTFLOW_API_KEY": API_KEY,
                    "TXTFLOW_READ_ONLY": "maybe",
                }
            )

    def test_empty_api_key_rejected(self) -> None:
        with pytest.raises(ConfigError):
            TxtFlowConfig(base_url=BASE_URL, api_key="   ")

    @pytest.mark.parametrize(
        "api_key",
        [
            "tf_live_secret with space",
            "tf_live_zażółć",
            "tf_live_line\nbreak",
        ],
    )
    def test_api_key_with_invalid_characters_rejected_without_echo(self, api_key: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            TxtFlowConfig(base_url=BASE_URL, api_key=api_key)
        assert api_key not in str(excinfo.value)
        assert "tf_live_" not in str(excinfo.value)

    def test_api_key_not_in_repr_or_str(self) -> None:
        config = TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY)
        assert API_KEY not in repr(config)
        assert API_KEY not in str(config)
        assert "api_key=" not in repr(config)

    @pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), float("-inf"), True])
    def test_timeout_must_be_finite_and_positive(self, timeout: float) -> None:
        with pytest.raises(ConfigError) as excinfo:
            TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY, timeout_seconds=timeout)
        assert str(excinfo.value) == "timeout_seconds must be a finite number greater than zero."

    @pytest.mark.parametrize("timeout", [10**400, -(10**400)])
    def test_huge_integer_timeout_raises_safe_config_error_not_overflow(self, timeout: int) -> None:
        with pytest.raises(ConfigError) as excinfo:
            TxtFlowConfig(base_url=BASE_URL, api_key=API_KEY, timeout_seconds=timeout)  # type: ignore[arg-type]
        assert str(excinfo.value) == "timeout_seconds must be a finite number greater than zero."
        assert "OverflowError" not in str(excinfo.value)


class TestPhoneNormalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("+63 (917) 123-4567", "+639171234567"),
            ("+1-555-010-0001", "+15550100001"),
            ("1 555 010 0001", "15550100001"),
            ("0917.123.4567", "09171234567"),
            ("  +44 20 7946 0958  ", "+442079460958"),
            ("1234567", "1234567"),
            ("123456789012345", "123456789012345"),
            ("Call +1 (555) 010-0001 now", "+15550100001"),
            ("++15550100001", "15550100001"),
            ("+1+555+010+0001", "15550100001"),
            ("001+1 555 010 0001", "00115550100001"),
        ],
    )
    def test_normalizes_like_api_without_guessing_country_code(
        self, raw: str, expected: str
    ) -> None:
        assert normalize_phone_number(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "123456",
            "1234567890123456",
            "call me",
            "123-456",
        ],
    )
    def test_invalid_phone_rejected(self, raw: str) -> None:
        with pytest.raises(ValidationError):
            normalize_phone_number(raw)


class TestBodyValidation:
    def test_body_is_trimmed(self) -> None:
        assert validate_body("  Hello there \n") == "Hello there"

    @pytest.mark.parametrize("body", ["", "   ", "\n\t "])
    def test_empty_or_whitespace_body_rejected(self, body: str) -> None:
        with pytest.raises(ValidationError, match="Message body is required"):
            validate_body(body)

    def test_4096_characters_accepted(self) -> None:
        body = "a" * 4096
        assert validate_body(body) == body

    def test_4097_characters_rejected(self) -> None:
        with pytest.raises(ValidationError, match="4096"):
            validate_body("a" * 4097)

    def test_non_string_body_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_body(None)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "body",
        [
            "Hello [name]",
            "Hello {name}",
            "Hello {{name}}",
            "[ order.id ]",
            "{ customer_name }",
            "{{ user.name }}",
            "Code [code] ready",
        ],
    )
    def test_template_placeholders_rejected_without_echoing_body(self, body: str) -> None:
        with pytest.raises(ValidationError) as excinfo:
            validate_body(body)
        message = str(excinfo.value)
        assert "exact preview is impossible" in message
        assert "placeholders" in message
        assert "Code" not in message
        assert "Hello" not in message

    @pytest.mark.parametrize(
        "body",
        [
            "Hello {name",
            "Hello name}",
            "Use [brackets sparingly",
            "Plain text without placeholders.",
            'JSON example {"a": 1} stays literal',
            "Range [1, 2] stays literal",
            "Arithmetic {a + b} stays literal",
        ],
    )
    def test_plain_matched_brace_text_without_template_pattern_allowed(self, body: str) -> None:
        assert validate_body(body) == body


class TestIdempotencyKeyValidation:
    def test_valid_key_is_trimmed(self) -> None:
        assert validate_idempotency_key("  order-1042  ") == "order-1042"

    def test_64_char_key_accepted(self) -> None:
        key = "k" * 64
        assert validate_idempotency_key(key) == key

    @pytest.mark.parametrize(
        "key",
        ["", "   ", "k" * 65, "line\nbreak", "tab\tkey", "zażółć"],
    )
    def test_invalid_keys_rejected(self, key: str) -> None:
        with pytest.raises(ValidationError):
            validate_idempotency_key(key)


class TestMessageDeviceAndMetadataValidation:
    def test_message_id_is_canonicalized(self) -> None:
        assert validate_message_id(MESSAGE_ID.upper()) == MESSAGE_ID

    @pytest.mark.parametrize("value", ["", "  ", "not-a-uuid", "1234"])
    def test_invalid_message_id_rejected(self, value: str) -> None:
        with pytest.raises(ValidationError):
            validate_message_id(value)

    def test_device_id_optional_and_canonical(self) -> None:
        assert validate_device_id(None) is None
        assert validate_device_id("   ") is None
        assert validate_device_id(DEVICE_ID.upper()) == DEVICE_ID

    def test_invalid_device_id_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_device_id("not-a-device")

    def test_metadata_valid(self) -> None:
        assert validate_metadata({"orderId": "1042"}) == {"orderId": "1042"}
        assert validate_metadata(None) is None

    def test_metadata_limits(self) -> None:
        fifty = {f"k{i}": "v" for i in range(50)}
        assert validate_metadata(fifty) == fifty
        with pytest.raises(ValidationError, match="50"):
            validate_metadata({f"k{i}": "v" for i in range(51)})
        with pytest.raises(ValidationError, match="4096"):
            validate_metadata({"big": "x" * 4096})

    def test_metadata_rejects_non_strings_and_empty_keys(self) -> None:
        with pytest.raises(ValidationError):
            validate_metadata({"count": 1})  # type: ignore[dict-item]
        with pytest.raises(ValidationError):
            validate_metadata({"  ": "value"})
        with pytest.raises(ValidationError):
            validate_metadata(["not", "a", "mapping"])  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", ["cli", "api", "secret-tag-998877", ""])
    def test_metadata_rejects_reserved_source_key_without_echoing_value(self, value: str) -> None:
        with pytest.raises(ValidationError) as excinfo:
            validate_metadata({"source": value})
        message = str(excinfo.value)
        assert message == "Metadata key 'source' is reserved by TxtFlow and cannot be supplied."
        if value:
            assert value not in message

    def test_metadata_allows_keys_that_only_contain_source_as_a_substring(self) -> None:
        assert validate_metadata({"sourceId": "cli", "campaignSource": "api"}) == {
            "sourceId": "cli",
            "campaignSource": "api",
        }

    def test_metadata_json_size_matches_api_ascii_encoding(self) -> None:
        # ensure_ascii=True in the API means each non-ASCII character costs 6 bytes.
        value = "é" * 680  # 680 * 6 = 4080, plus {"k":"..."} overhead = 4088
        assert validate_metadata({"k": value}) == {"k": value}
        value_too_big = "é" * 683
        with pytest.raises(ValidationError):
            validate_metadata({"k": value_too_big})

    def test_parse_metadata_options(self) -> None:
        assert parse_metadata_options(None) is None
        assert parse_metadata_options([]) is None
        assert parse_metadata_options(["orderId=1042", "campaign= spring "]) == {
            "orderId": "1042",
            "campaign": "spring",
        }
        assert parse_metadata_options(["token=a=b"]) == {"token": "a=b"}
        assert parse_metadata_options([" key = value "]) == {"key": "value"}

    @pytest.mark.parametrize(
        "item",
        ["source=cli", " source = secret-tag-998877 ", "source="],
    )
    def test_parse_metadata_options_rejects_reserved_source_without_echoing_value(
        self, item: str
    ) -> None:
        with pytest.raises(ValidationError) as excinfo:
            parse_metadata_options([item])
        message = str(excinfo.value)
        assert "reserved by TxtFlow" in message
        assert "source" in message
        assert "cli" not in message
        assert "secret-tag-998877" not in message

    @pytest.mark.parametrize(
        "items",
        [
            ["missing-equals"],
            ["=value"],
            ["a=1", "a=2"],
        ],
    )
    def test_parse_metadata_options_rejects_bad_input(self, items: list[str]) -> None:
        with pytest.raises(ValidationError):
            parse_metadata_options(items)


class TestSendRequestAndTimings:
    def test_build_send_request_normalizes_and_builds_payload(self) -> None:
        request = build_send_request(
            "+1 (555) 010-0001",
            "  Hello  ",
            " order-1042 ",
            device_id=DEVICE_ID.upper(),
            metadata={"orderId": "1042"},
        )
        assert request.to == PHONE
        assert request.body == "Hello"
        assert request.idempotency_key == "order-1042"
        assert request.device_id == DEVICE_ID
        assert request.payload() == {
            "to": PHONE,
            "body": "Hello",
            "deviceId": DEVICE_ID,
            "metadata": {"orderId": "1042"},
        }
        expected_preview = {
            "to": PHONE,
            "body": "Hello",
            "characters": 5,
            "idempotencyKey": "order-1042",
            "deviceId": DEVICE_ID,
            "metadata": {"orderId": "1042"},
        }
        assert request.preview() == expected_preview
        assert json.loads(json.dumps(request.preview())) == expected_preview

    def test_build_send_request_omits_unset_optional_fields(self) -> None:
        request = build_send_request(PHONE, "Hello", "key-1")
        assert request.payload() == {"to": PHONE, "body": "Hello"}
        assert request.preview() == {
            "to": PHONE,
            "body": "Hello",
            "characters": 5,
            "idempotencyKey": "key-1",
            "deviceId": None,
            "metadata": None,
        }

    def test_build_send_request_rejects_reserved_source_metadata(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            build_send_request(
                PHONE,
                "Hello",
                "key-1",
                metadata={"orderId": "1042", "source": "secret-tag-998877"},
            )
        message = str(excinfo.value)
        assert "reserved by TxtFlow" in message
        assert "secret-tag-998877" not in message
        assert "1042" not in message

    @pytest.mark.parametrize("value", [1, 0.5, 120.0])
    def test_positive_seconds_accepted(self, value: float) -> None:
        assert validate_positive_seconds(value, name="timeout") == float(value)

    @pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "5"])
    def test_invalid_seconds_rejected(self, value: object) -> None:
        with pytest.raises(ValidationError):
            validate_positive_seconds(value, name="timeout")  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", [5, 120, 300])
    def test_wait_timeout_bounds_accepted(self, value: float) -> None:
        assert validate_wait_timeout(value) == float(value)

    @pytest.mark.parametrize("value", [4.9, 0, -1, 300.1, float("nan"), float("inf")])
    def test_wait_timeout_out_of_bounds_rejected(self, value: float) -> None:
        with pytest.raises(ValidationError):
            validate_wait_timeout(value)

    @pytest.mark.parametrize("value", [2, 5, 300])
    def test_wait_interval_bounds_accepted(self, value: float) -> None:
        assert validate_wait_interval(value) == float(value)

    @pytest.mark.parametrize("value", [1.9, 0.5, 0, -1, 300.1, float("nan"), float("inf")])
    def test_wait_interval_out_of_bounds_rejected(self, value: float) -> None:
        with pytest.raises(ValidationError):
            validate_wait_interval(value)

    def test_build_send_request_error_does_not_echo_body(self) -> None:
        secret_body = "Your OTP is 493827"
        with pytest.raises(ValidationError) as excinfo:
            build_send_request("bad", secret_body, "key-1")
        assert secret_body not in str(excinfo.value)
        assert BODY not in str(excinfo.value)
