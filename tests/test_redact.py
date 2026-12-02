"""Unit tests for secret redaction."""

from __future__ import annotations

import unittest

from memory_mcp.redact import REDACTED, redact_secrets


class RedactTests(unittest.TestCase):
    def test_redacts_api_keys_and_tokens(self) -> None:
        anthropic_key = "sk-" + "ant-" + "api03_abcdefghijklmnop123456"
        openai_key = "sk-" + "proj-" + "1234567890abcdefghijklmnop"
        github_pat = "gh" + "p_" + "1234567890abcdefghij1234567890"
        aws_key = "AK" + "IA" + "IOSFODNN7EXAMPLE"
        google_key = "AI" + "za" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe"
        slack_tok = "xox" + "b-" + "1234567890-abcdef123456"

        text = (
            f"keys: {anthropic_key}, {openai_key}, {github_pat}, "
            f"{aws_key}, {google_key}, {slack_tok}"
        )
        scrubbed = redact_secrets(text)
        for secret in (anthropic_key, openai_key, github_pat, aws_key, google_key, slack_tok):
            self.assertNotIn(secret, scrubbed)
        self.assertEqual(scrubbed.count(REDACTED), 6)

    def test_redacts_bearer_and_url_passwords_while_keeping_context(self) -> None:
        bearer = "Authorization: Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc"
        db_url = "postgres://appuser:" + "superSecretPass99" + "@db.internal:5432/prod"
        env_line = "STRIPE_API_KEY=" + "custom_nonstandard_secret_value_123"

        scrubbed = redact_secrets(f"{bearer}\n{db_url}\n{env_line}")
        self.assertIn("Authorization: Bearer [REDACTED]", scrubbed)
        self.assertIn("postgres://appuser:[REDACTED]@db.internal:5432/prod", scrubbed)
        self.assertIn("STRIPE_API_KEY=[REDACTED]", scrubbed)
        self.assertNotIn("superSecretPass99", scrubbed)
        self.assertNotIn("custom_nonstandard_secret_value_123", scrubbed)

    def test_redacts_private_key_block(self) -> None:
        pem = (
            "-----BEGIN RSA " + "PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEA1234567890\n"
            "-----END RSA " + "PRIVATE KEY-----"
        )
        scrubbed = redact_secrets(f"before\n{pem}\nafter")
        self.assertEqual(scrubbed, "before\n[REDACTED PRIVATE KEY]\nafter")

    def test_preserves_normal_code_and_identifiers(self) -> None:
        code = "def handle_auth(session_timeout=900):\n    return 'src/auth.php'\n"
        self.assertEqual(redact_secrets(code), code)

    def test_redacts_hf_jwt_yaml_json_and_query_tokens(self) -> None:
        hf_tok = "hf" + "_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ1234"
        jwt_tok = (
            "ey" + "JhbGciOiJIUzI1NiJ9."
            "ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        yaml_line = "password: " + "verySecretYamlPass99"
        json_line = '{"api_key": "' + "json_secret_value_12345" + '"}'
        url_line = "https://example.com/hook?token=" + "urlQuerySecretToken987654" + "&ok=1"

        scrubbed = redact_secrets(
            "\n".join([hf_tok, jwt_tok, yaml_line, json_line, url_line])
        )
        for secret in (
            hf_tok,
            jwt_tok,
            "verySecretYamlPass99",
            "json_secret_value_12345",
            "urlQuerySecretToken987654",
        ):
            self.assertNotIn(secret, scrubbed)
        self.assertIn("password: [REDACTED]", scrubbed)
        self.assertIn('"api_key": "[REDACTED]"', scrubbed)
        self.assertIn("?token=[REDACTED]&ok=1", scrubbed)


    def test_keeps_type_annotations_on_sensitive_field_names(self) -> None:
        code = (
            "def login(username: str, password: Optional[str]) -> bool:\n"
            "class Settings(BaseModel):\n"
            "    api_key: SecretStr\n"
            "    password: constr(min_length=8)\n"
            "    client_secret: pydantic.SecretStr\n"
        )
        self.assertEqual(redact_secrets(code), code)

        # Real values still go: quoted ones always, unquoted ones unless code-shaped
        secrets = [
            'password: "Lettersonlysecret"',
            "db_password: s3cr3t-value!",
            "password: Passw0rd99",
            "password: hunterhunter",
            "api_key: s3cr[et99",
            "password: abc(def)ghi99",
        ]
        scrubbed = redact_secrets("\n".join(secrets))
        for line in secrets:
            value = line.split(": ", 1)[1].strip('"')
            self.assertNotIn(value, scrubbed)
        self.assertIn('password: "[REDACTED]"', scrubbed)


if __name__ == "__main__":
    unittest.main()
