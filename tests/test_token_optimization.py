"""Unit tests for token optimization: spec compiler, prompt normalizer, reference resolution, and MCP registration."""

from __future__ import annotations

import hashlib
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server
from orchestrator import normalizer, spec_compiler
from orchestrator.telemetry_db import STAGE_LABELS


class TestTokenOptimization(unittest.IsolatedAsyncioTestCase):
    async def test_english_bypass(self) -> None:
        english_md = (
            "# Authentication Architecture\n\n"
            "Implement JWT token validation and refresh rotation for API routes.\n\n"
            "```python\n"
            "# Türkçe yorum: kullanıcı doğrulama ve oturum kontrolü için örnek\n"
            'STATUS_MSG = "Bağlantı başarılı ve şifre güncellendi"\n'
            "```\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "auth_spec.md"
            md_path.write_text(english_md, encoding="utf-8")

            with patch.object(spec_compiler, "_call_fast_llm", new_callable=AsyncMock) as mock_spec_llm:
                res = await spec_compiler.compile_file(str(md_path), cwd=tmp)

            self.assertEqual(mock_spec_llm.await_count, 0)
            self.assertFalse(res["translated"])
            self.assertFalse(res["cached"])
            self.assertEqual(res["saved_tokens"], 0)
            self.assertIsNone(res["cache_path"])
            self.assertEqual(res["content"], english_md)

        english_goal = "Refactor auth middleware to validate JWT expiration and return 401 on invalid tokens."
        with patch.object(normalizer, "_call_fast_llm", new_callable=AsyncMock) as mock_norm_llm:
            normalized, saved_tokens = await normalizer.normalize_field(english_goal)

        self.assertEqual(mock_norm_llm.await_count, 0)
        self.assertEqual((normalized, saved_tokens), (english_goal, 0))

    async def test_code_block_preservation(self) -> None:
        py_block = (
            "```python\n"
            "# Kullanıcı doğrulama ve şifre kontrolü için yardımcı fonksiyon\n"
            "def dogrula(kullanici_adi: str) -> str:\n"
            '    mesaj = "Hoş geldiniz, işlem başarıyla tamamlandı!"\n'
            '    return f"{kullanici_adi}: {mesaj}"\n'
            "```"
        )
        bash_block = (
            "```bash\n"
            "# Ortam değişkenlerini yükle ve servisi başlat\n"
            'export APP_STATUS="Bağlantı kuruldu ve sunucu hazır"\n'
            "python -m unittest tests/test_token_optimization.py -v\n"
            "```"
        )
        turkish_md = (
            "# Kimlik Doğrulama ve Oturum Yönetimi\n\n"
            "Bu belge, yeni kimlik doğrulama servisinin yapısı ve güvenlik gereksinimleri için hazırlanmıştır.\n\n"
            f"{py_block}\n\n"
            "## Kurulum ve Çalıştırma\n\n"
            "Servisi yerel ortamda başlatmak için aşağıdaki betiği kullanın ve çıktıların doğruluğunu kontrol edin.\n\n"
            f"{bash_block}\n"
        )

        async def fake_translate(_cfg: object, _system: str, user_text: str) -> str:
            placeholders = re.findall(r"__CODE_BLOCK_\d+__", user_text)
            placeholder_lines = "\n\n".join(placeholders)
            if "Kimlik" in user_text:
                return f"# Authentication and Session Management\n\nImplement auth and security requirements.\n\n{placeholder_lines}"
            return f"## Setup and Run\n\nRun the script below locally.\n\n{placeholder_lines}"

        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "turkish_spec.md"
            md_path.write_text(turkish_md, encoding="utf-8")

            with patch.object(spec_compiler, "_call_fast_llm", side_effect=fake_translate) as mock_llm:
                res = await spec_compiler.compile_file(str(md_path), cwd=tmp)

        self.assertGreaterEqual(mock_llm.await_count, 1)
        self.assertTrue(res["translated"])
        self.assertFalse(res["cached"])
        self.assertIn(py_block, res["content"])
        self.assertIn(bash_block, res["content"])
        self.assertNotIn("__CODE_BLOCK_", res["content"])

    async def test_cache_hit(self) -> None:
        turkish_md = (
            "# Önbellek Test Planı\n\n"
            "Bu görev, veritabanı bağlantısı ve önbellek yönetimi için hızlı bir servis oluşturmayı amaçlar.\n"
        )
        expected_sha16 = hashlib.sha256(turkish_md.encode("utf-8")).hexdigest()[:16]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            md_path = tmp_path / "mimari_plan.md"
            md_path.write_text(turkish_md, encoding="utf-8")
            expected_cache = tmp_path / ".orchestrator_cache" / "specs" / f"mimari_plan_{expected_sha16}.en.md"

            with patch.object(
                spec_compiler,
                "_call_fast_llm",
                new_callable=AsyncMock,
                return_value="# Cache Test Plan\n\nBuild DB connection and cache service.",
            ) as mock_llm:
                res1 = await spec_compiler.compile_file(str(md_path), cwd=tmp)
                first_call_count = mock_llm.await_count
                res2 = await spec_compiler.compile_file(str(md_path), cwd=tmp)

            self.assertEqual(first_call_count, 1)
            self.assertEqual(mock_llm.await_count, 1)
            self.assertFalse(res1["cached"])
            self.assertTrue(res1["translated"])
            self.assertTrue(res2["cached"])
            self.assertTrue(res2["translated"])
            self.assertEqual(res2["content"], res1["content"])
            self.assertEqual(Path(res2["cache_path"]), expected_cache)
            self.assertTrue(expected_cache.is_file())

    async def test_resolve_reference_files(self) -> None:
        turkish_md = (
            "# Görev Tanımı\n\n"
            "Kullanıcı profili ve yetkilendirme modülü için uç noktaları güncelleyin.\n"
        )
        english_md = "# API Spec\n\nKeep existing REST conventions for user profiles.\n"
        py_src = "def health() -> str:\n    return 'ok'\n"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tr_path = tmp_path / "gorev.md"
            en_path = tmp_path / "architecture.md"
            py_path = tmp_path / "app.py"
            tr_path.write_text(turkish_md, encoding="utf-8")
            en_path.write_text(english_md, encoding="utf-8")
            py_path.write_text(py_src, encoding="utf-8")

            with (
                patch.object(server, "record_stage_event", new_callable=MagicMock) as mock_telemetry,
                patch.object(
                    spec_compiler,
                    "_call_fast_llm",
                    new_callable=AsyncMock,
                    return_value="# Task Spec\n\nUpdate user profile and auth endpoints.",
                ),
            ):
                resolved = await server.resolve_reference_files(
                    [str(tr_path), str(en_path), str(py_path)],
                    cwd=tmp,
                )

            self.assertGreaterEqual(mock_telemetry.call_count, 1)

            self.assertEqual(len(resolved), 3)
            resolved_tr = Path(resolved[0])
            self.assertNotEqual(resolved_tr, tr_path)
            self.assertTrue(resolved_tr.is_file())
            self.assertEqual(resolved_tr.parent, tmp_path / ".orchestrator_cache" / "specs")
            self.assertTrue(resolved_tr.name.endswith(".en.md"))
            self.assertEqual(resolved[1], str(en_path))
            self.assertEqual(resolved[2], str(py_path))

    async def test_server_smoke_and_normalizer(self) -> None:
        tool_names = [tool.name for tool in server.mcp._tool_manager.list_tools()]
        self.assertIn("load_spec", tool_names)
        self.assertIn("spec_compiler", STAGE_LABELS)
        self.assertIn("prompt_normalizer", STAGE_LABELS)

        turkish_spec = (
            "# Dağıtım Rehberi\n\n"
            "Uygulama derlemesi ve test doğrulaması için gerekli adımları sırasıyla uygulayın.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            spec_path = tmp_path / "dagitim.md"
            spec_path.write_text(turkish_spec, encoding="utf-8")

            with (
                patch.object(server, "record_stage_event", new_callable=MagicMock) as mock_telemetry,
                patch.object(
                    spec_compiler,
                    "_call_fast_llm",
                    new_callable=AsyncMock,
                    return_value="# Deployment Guide\n\nRun build and test verification steps.",
                ),
            ):
                compiled_text = await server.load_spec(str(spec_path), cwd=tmp)

            mock_telemetry.assert_called_once()
            self.assertEqual(mock_telemetry.call_args.kwargs["stage"], "spec_compiler")

        self.assertIn("Deployment Guide", compiled_text)

        turkish_instruction = "Kullanıcı giriş sayfası için doğrulama ekle ve hata mesajlarını düzelt."
        expected_en = "Add validation and fix error messages for login page."
        with patch.object(
            normalizer,
            "_call_fast_llm",
            new_callable=AsyncMock,
            return_value=expected_en,
        ) as mock_norm_llm:
            normalized, saved_tokens = await normalizer.normalize_field(turkish_instruction)

        self.assertEqual(mock_norm_llm.await_count, 1)
        self.assertEqual(normalized, expected_en)
        self.assertGreaterEqual(saved_tokens, 0)


if __name__ == "__main__":
    unittest.main()
