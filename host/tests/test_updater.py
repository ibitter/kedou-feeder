"""test_updater.py - 更新模块的纯函数测试（不联网）"""
from __future__ import annotations

import os
import sys
import unittest

HOST_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HOST_DIR)

import updater  # noqa: E402


class TestVersionCompare(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(updater.parse_version("1.5.0"), (1, 5, 0))
        self.assertEqual(updater.parse_version("fw-v3.8"), (3, 8))
        self.assertEqual(updater.parse_version(""), (0,))

    def test_is_newer(self):
        self.assertTrue(updater.is_newer("1.5.0", "1.4.0"))
        self.assertTrue(updater.is_newer("3.10", "3.9"))
        self.assertTrue(updater.is_newer("1.5", "1.4.9"))
        self.assertFalse(updater.is_newer("1.5.0", "1.5.0"))
        self.assertFalse(updater.is_newer("1.4.0", "1.5.0"))
        self.assertFalse(updater.is_newer("", "1.5.0"))     # 拿不到版本不提示更新
        self.assertFalse(updater.is_newer("1.5", "1.5.0"))  # 长度不齐按 0 补齐


class TestReleaseParsing(unittest.TestCase):
    def test_fw_version_of(self):
        self.assertEqual(updater.fw_version_of({"tag_name": "fw-v3.8"}), "3.8")
        self.assertEqual(updater.fw_version_of({"tag_name": "fw-v3.10"}), "3.10")
        self.assertEqual(updater.fw_version_of({"tag_name": "other"}), "other")

    def test_asset_url(self):
        rel = {"assets": [
            {"name": "feeder_image.hex", "browser_download_url": "https://x/hex"},
            {"name": "app_manifest.json", "browser_download_url": "https://x/man"},
        ]}
        self.assertEqual(updater.asset_url(rel, "feeder_image.hex"), "https://x/hex")
        self.assertEqual(updater.asset_url(rel, "app_manifest.json"), "https://x/man")
        self.assertIsNone(updater.asset_url(rel, "missing.bin"))
        self.assertIsNone(updater.asset_url({}, "feeder_image.hex"))

    def test_parse_sha256(self):
        sums = ("a" * 64 + "  feeder_image.hex\n" +
                "b" * 64 + " *other.bin\n")
        self.assertEqual(updater.parse_sha256(sums), "a" * 64)
        self.assertEqual(updater.parse_sha256(sums, "other.bin"), "b" * 64)
        self.assertIsNone(updater.parse_sha256("garbage"))
        self.assertIsNone(updater.parse_sha256(sums, "none.hex"))


class TestAccessModes(unittest.TestCase):
    def setUp(self):
        self.saved = updater.get_config()
        self.rel = {"tag_name": "fw-v3.8", "assets": [
            {"name": "feeder_image.hex",
             "browser_download_url": "https://github.com/ibitter/kedou-feeder/"
                                     "releases/download/fw-v3.8/feeder_image.hex"},
        ]}

    def tearDown(self):
        updater.configure(**self.saved)

    def test_direct_uses_release_asset(self):
        updater.configure("direct")
        self.assertEqual(updater.download_url(self.rel, "feeder_image.hex"),
                         self.rel["assets"][0]["browser_download_url"])

    def test_jsdelivr_uses_git_path_on_main(self):
        updater.configure("mirror", "cdn.jsdelivr.net")
        self.assertEqual(
            updater.download_url(self.rel, "feeder_image.hex"),
            "https://cdn.jsdelivr.net/gh/ibitter/kedou-feeder@main/dist/feeder_image.hex")
        updater.configure("mirror", "fastly.jsdelivr.net")
        self.assertTrue(updater.download_url(self.rel, "feeder_image.hex")
                        .startswith("https://fastly.jsdelivr.net/gh/"))

    def test_jsdelivr_missing_asset_still_maps_to_git(self):
        # Release 里没有助手附件时，jsDelivr 仍可按 git 路径尝试（404 由网络层报错）
        updater.configure("mirror", "cdn.jsdelivr.net")
        url = updater.download_url(self.rel, "PhotonFeederAssistant.exe")
        self.assertIn("/dist/", url)
        self.assertTrue(url.endswith(".exe"))
        self.assertNotIn("飞达", url)          # 中文必须被 URL 编码

    def test_custom_mirror_prefixes_original_url(self):
        updater.configure("mirror", "custom", "https://gh-proxy.com")   # 无尾斜杠
        self.assertEqual(updater.download_url(self.rel, "feeder_image.hex"),
                         "https://gh-proxy.com/" +
                         self.rel["assets"][0]["browser_download_url"])

    def test_probe_urls(self):
        self.assertEqual(updater.probe_url("direct"), updater.PROBE_RAW)
        self.assertEqual(updater.probe_url("mirror", "cdn.jsdelivr.net"),
                         "https://cdn.jsdelivr.net/gh/ibitter/kedou-feeder@main/README.md")
        self.assertEqual(updater.probe_url("mirror", "custom", "https://gh-proxy.com/"),
                         "https://gh-proxy.com/" + updater.PROBE_RAW)

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            updater.configure("http")
        with self.assertRaises(ValueError):
            updater.configure("mirror", "unknown-mirror")

    def test_get_config_is_copy(self):
        cfg = updater.get_config()
        cfg["mode"] = "mirror"
        self.assertNotEqual(updater.get_config()["mode"], cfg["mode"])


class TestApiFallback(unittest.TestCase):
    def setUp(self):
        self.saved = updater.get_config()

    def tearDown(self):
        updater.configure(**self.saved)

    def test_synthetic_release_urls(self):
        rel = updater.synthetic_release({"app_version": "1.6.1", "firmware": "3.8"})
        self.assertEqual(rel["tag_name"], "fw-v3.8")
        self.assertTrue(rel["synthetic"])
        self.assertEqual(rel["_manifest"]["app_version"], "1.6.1")
        hex_url = updater.asset_url(rel, "feeder_image.hex")
        self.assertEqual(
            hex_url, "https://github.com/ibitter/kedou-feeder/"
                     "releases/download/fw-v3.8/feeder_image.hex")
        # synthetic Release 也能走 jsDelivr 镜像
        updater.configure("mirror", "cdn.jsdelivr.net")
        self.assertEqual(updater.download_url(rel, "feeder_image.hex"),
                         "https://cdn.jsdelivr.net/gh/ibitter/kedou-feeder@main/"
                         "dist/feeder_image.hex")

    def test_manifest_candidates_no_duplicate(self):
        updater.configure("mirror", "cdn.jsdelivr.net")
        urls = updater.manifest_candidates()
        self.assertEqual(len(urls), len(set(urls)))
        # raw 无 CDN 缓存、版本最及时，必须排在 jsDelivr 之前
        self.assertIn("raw.githubusercontent.com", urls[0])
        self.assertIn("jsdelivr.net", urls[-1])
        updater.configure("direct")
        self.assertIn("raw.githubusercontent.com", updater.manifest_candidates()[0])
        updater.configure("mirror", "custom", "https://gh-proxy.com/")
        self.assertTrue(updater.manifest_candidates()[0].startswith("https://gh-proxy.com/"))

    def test_fallback_when_api_limited(self):
        from unittest import mock
        updater.configure("direct")
        with mock.patch.object(updater, "get_latest_release",
                               side_effect=updater.UpdateError("HTTP 403")):
            with mock.patch.object(updater, "_http_get",
                                   return_value=b'{"app_version":"1.6.1","firmware":"3.8"}'):
                rel, source = updater.get_release_with_fallback()
        self.assertTrue(rel["synthetic"])
        self.assertEqual(rel["tag_name"], "fw-v3.8")
        self.assertIn("公开仓清单", source)

    def test_all_channels_fail_raises(self):
        from unittest import mock
        with mock.patch.object(updater, "get_latest_release",
                               side_effect=updater.UpdateError("HTTP 403")):
            with mock.patch.object(updater, "_http_get",
                                   side_effect=updater.UpdateError("timeout")):
                with self.assertRaises(updater.UpdateError):
                    updater.get_release_with_fallback()


    def test_sha256_missing_rejected(self):
        """SUMS 缺失/不含目标文件时必须拒绝，不能静默跳过校验。"""
        rel = {"tag_name": "fw-v3.9", "assets": [
            {"name": "feeder_image.hex",
             "browser_download_url": "https://github.com/x/y/releases/download/fw-v3.9/hex"},
        ]}
        with self.assertRaises(updater.UpdateError):
            updater._sha256_of_sums(rel, ("feeder_image.hex",), "固件")

    def test_app_sha256_lookup_prefers_ascii_name(self):
        sums = ("a" * 64 + "  PhotonFeederAssistant.exe\n" +
                "a" * 64 + "  Photon飞达管理助手.exe\n")
        self.assertEqual(updater.parse_sha256(sums, "PhotonFeederAssistant.exe"), "a" * 64)
        self.assertEqual(updater.parse_sha256(sums, "Photon飞达管理助手.exe"), "a" * 64)


if __name__ == "__main__":
    unittest.main()
