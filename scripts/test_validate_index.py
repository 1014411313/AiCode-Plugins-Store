import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import validate_index as validator


def plugin(plugin_id, repository="https://github.com/Owner/plugins", version="1.0.0"):
    return {
        "id": plugin_id,
        "name": "Demo",
        "description": "Demo plugin",
        "author": plugin_id.split(".")[0],
        "repository": repository,
        "version": version,
    }


class ValidateIndexTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(directory) / "base.json"
        self.current = Path(directory) / "index.json"
        self.author_id = 1234
        validator.errors.clear()
        validator.warnings.clear()
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.api = self.enterContext(patch.object(validator, "api_get"))
        self.download = self.enterContext(patch.object(validator, "download_asset"))
        self.repository = {"full_name": "Owner/plugins", "owner": {"type": "User", "id": 1234}}

    def write_index(self, path, plugins):
        path.write_text(json.dumps({"schema_version": 1, "plugins": plugins}), encoding="utf-8")

    def validate(self, base, current):
        self.write_index(self.base, base)
        self.write_index(self.current, current)
        return self.run_validator()

    def run_validator(self):
        return validator.validate_index(self.current, validator.DEFAULT_SCHEMA, self.base, self.author_id)

    def mock_release(self, *plugins, repositories=None):
        repositories = repositories or {}
        packages = {}
        for entry in plugins:
            manifest = {
                "id": entry["id"],
                "version": entry["version"],
                "publisher": entry["author"],
                "repository": entry["repository"],
                "name": entry["name"],
                "description": entry["description"],
            }
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                archive.writestr("plugin.json", json.dumps(manifest))
            packages[f"{entry['id']}_{entry['version']}.zip"] = data.getvalue()
        releases = [{"assets": [{"name": name} for name in packages]}]

        def api_get(path):
            if "/releases?" in path:
                return releases
            for name, info in repositories.items():
                if path == f"/repos/{name}":
                    return info
            return self.repository

        self.api.side_effect = api_get
        self.download.side_effect = lambda asset, _: packages[asset["name"]]

    def test_single_new_plugin(self):
        old = plugin("publisher.stable", "https://github.com/Other/old")
        added = plugin("publisher.new")
        self.mock_release(added)

        self.assertEqual(self.validate([old], [old, added]), 1)
        self.assertEqual(validator.errors, [])
        self.assertIn("新增: publisher.new", self.output.getvalue())
        self.assertEqual(self.api.call_args_list, [
            call("/repos/Owner/plugins"), call("/repos/Owner/plugins/releases?per_page=100"),
        ])
        self.download.assert_called_once()

    def test_new_plugin_at_head_or_middle_is_rejected_before_network_requests(self):
        first = plugin("publisher.first")
        second = plugin("publisher.second")
        added = plugin("publisher.new")
        for position, current in (("head", [added, first, second]), ("middle", [first, added, second])):
            with self.subTest(position=position):
                validator.errors.clear()
                self.assertEqual(self.validate([first, second], current), 0)
                self.assertIn("publisher.new: 新增插件必须添加到 plugins 数组末尾", validator.errors[0])
                self.api.assert_not_called()
                self.download.assert_not_called()

    def test_multiple_fields_can_change_for_one_plugin(self):
        old = plugin("publisher.stable", "https://github.com/Other/old")
        prior = plugin("publisher.updated")
        updated = dict(prior, version="1.1.0", description="Updated demo plugin")
        self.mock_release(updated)

        self.assertEqual(self.validate([old, prior], [updated, old]), 1)
        self.assertEqual(validator.errors, [])
        self.assertIn("更新: publisher.updated", self.output.getvalue())
        self.assertEqual(self.api.call_args_list, [
            call("/repos/Owner/plugins"), call("/repos/Owner/plugins/releases?per_page=100"),
        ])
        self.download.assert_called_once()

    def test_multiple_plugin_changes_are_rejected_before_network_requests(self):
        first = plugin("publisher.first")
        second = plugin("publisher.second")
        current = [dict(first, version="1.1.0"), dict(second, version="1.1.0")]
        for kind, base in (("two additions", []), ("two updates", [first, second]), ("mixed", [first])):
            with self.subTest(kind=kind):
                validator.errors.clear()
                self.assertEqual(self.validate(base, current), 0)
                self.assertIn("最多只能新增、更新或删除一个插件，本次涉及 2 个", validator.errors[0])
                self.api.assert_not_called()
                self.download.assert_not_called()

    def test_reorder_and_json_field_order_do_not_fetch_assets(self):
        first = plugin("publisher.first")
        second = plugin("publisher.second")
        reordered = dict(reversed(list(first.items())))

        self.assertEqual(self.validate([first, second], [second, reordered]), 0)
        self.assertEqual(validator.errors, [])
        self.api.assert_not_called()
        self.download.assert_not_called()

    def test_localized_key_order_can_change_the_displayed_text(self):
        first = dict(plugin("publisher.first"), name={"fr": "Français", "de": "Deutsch"})
        reordered = dict(first, name={"de": "Deutsch", "fr": "Français"})
        self.mock_release(reordered)

        self.assertEqual(self.validate([first], [reordered]), 1)
        self.assertEqual(validator.errors, [])
        self.download.assert_called_once()

    def test_non_owner_cannot_add_or_update(self):
        entry = plugin("publisher.first")
        self.api.return_value = self.repository
        self.author_id = 5678
        for base in ([], [dict(entry, version="0.9.0")]):
            with self.subTest(base=base):
                validator.errors.clear()
                self.api.reset_mock()
                self.validate(base, [entry])
                self.assertIn("PR 作者必须是", validator.errors[0])
                self.api.assert_called_once_with("/repos/Owner/plugins")
        self.download.assert_not_called()

    def test_organization_cannot_use_the_personal_owner_check(self):
        self.api.return_value = dict(self.repository, owner={"type": "Organization", "id": 1234})
        self.validate([], [plugin("publisher.first")])
        self.assertIn("个人仓库所有者", validator.errors[0])
        self.download.assert_not_called()

    def test_redirected_repository_requires_maintainer_review(self):
        self.api.return_value = dict(self.repository, full_name="NewOwner/plugins")
        entry = plugin("publisher.first")
        self.validate([entry], [dict(entry, version="1.1.0")])
        self.assertIn("仓库已迁移或更名", validator.errors[0])
        self.download.assert_not_called()

    def test_owner_can_change_repository(self):
        old = plugin("publisher.first", "https://github.com/OldOwner/plugins")
        updated = dict(old, repository="https://github.com/Owner/plugins", version="1.1.0")
        old_repository = {"full_name": "OldOwner/plugins", "owner": {"type": "User", "id": 1234}}
        self.mock_release(updated, repositories={"OldOwner/plugins": old_repository})

        self.assertEqual(self.validate([old], [updated]), 1)
        self.assertEqual(validator.errors, [])
        self.assertIn("更新: publisher.first", self.output.getvalue())
        self.api.assert_any_call("/repos/OldOwner/plugins")
        self.api.assert_any_call("/repos/Owner/plugins")
        self.download.assert_called_once()

    def test_non_owner_cannot_change_repository(self):
        old = plugin("publisher.first", "https://github.com/OldOwner/plugins")
        updated = dict(old, repository="https://github.com/Owner/plugins", version="1.1.0")
        old_repository = {"full_name": "OldOwner/plugins", "owner": {"type": "User", "id": 5678}}
        self.mock_release(updated, repositories={"OldOwner/plugins": old_repository})

        self.validate([old], [updated])
        self.assertIn("PR 作者必须是原仓库 OldOwner/plugins 的个人仓库所有者", validator.errors[0])
        self.api.assert_called_once_with("/repos/OldOwner/plugins")
        self.download.assert_not_called()

    def test_repository_change_requires_ownership_of_new_repository(self):
        old = plugin("publisher.first", "https://github.com/OldOwner/plugins")
        updated = dict(old, repository="https://github.com/Owner/plugins", version="1.1.0")
        old_repository = {"full_name": "OldOwner/plugins", "owner": {"type": "User", "id": 1234}}
        self.repository = {"full_name": "Owner/plugins", "owner": {"type": "User", "id": 5678}}
        self.mock_release(updated, repositories={"OldOwner/plugins": old_repository})

        self.validate([old], [updated])
        self.assertIn("PR 作者必须是 Owner/plugins 的个人仓库所有者", validator.errors[0])
        self.download.assert_not_called()

    def test_repository_comparison_ignores_case_and_url_suffix(self):
        old = plugin("publisher.first")
        updated = dict(old, repository="https://github.com/owner/PLUGINS.git/")
        self.mock_release(updated)

        self.assertEqual(self.validate([old], [updated]), 1)
        self.assertEqual(validator.errors, [])
        self.api.assert_any_call("/repos/owner/PLUGINS")

    def test_owner_can_delete_plugin(self):
        entry = plugin("publisher.first")
        self.api.return_value = self.repository

        self.assertEqual(self.validate([entry], []), 1)
        self.assertEqual(validator.errors, [])
        self.assertIn("删除: publisher.first", self.output.getvalue())
        self.api.assert_called_once_with("/repos/Owner/plugins")
        self.download.assert_not_called()

    def test_non_owner_cannot_delete_plugin(self):
        entry = plugin("publisher.first")
        self.api.return_value = self.repository
        self.author_id = 5678

        self.assertEqual(self.validate([entry], []), 0)
        self.assertIn("PR 作者必须是原仓库 Owner/plugins 的个人仓库所有者", validator.errors[0])
        self.api.assert_called_once_with("/repos/Owner/plugins")
        self.download.assert_not_called()

    def test_deleted_repository_must_be_accessible(self):
        entry = plugin("publisher.first")
        self.api.return_value = None

        self.assertEqual(self.validate([entry], []), 0)
        self.assertIn("原仓库 Owner/plugins 不存在或不可访问", validator.errors[0])
        self.api.assert_called_once_with("/repos/Owner/plugins")

    def test_delete_and_add_together_are_rejected(self):
        self.validate([plugin("publisher.old")], [plugin("publisher.new")])
        self.assertIn("本次涉及 2 个", validator.errors[0])
        self.api.assert_not_called()

    def test_delete_and_rename_are_rejected(self):
        self.validate([plugin("publisher.first"), plugin("publisher.second")], [plugin("publisher.third")])
        self.assertIn("本次涉及 3 个", validator.errors[0])
        self.api.assert_not_called()

    def test_duplicate_ids_are_rejected_before_fetching_releases(self):
        entry = plugin("publisher.first")
        self.validate([entry], [entry, dict(entry, version="1.1.0")])
        self.assertIn("插件 ID 重复", validator.errors[0])
        self.api.assert_not_called()

    def test_duplicate_json_keys_are_rejected_before_comparing(self):
        self.write_index(self.base, [])
        self.current.write_text('{"schema_version":1,"plugins":[],"plugins":[]}', encoding="utf-8")
        self.run_validator()
        self.assertIn("JSON 字段重复", validator.errors[0])
        self.api.assert_not_called()

    def test_invalid_schema_fails_before_fetching_releases(self):
        self.validate([], [dict(plugin("publisher.first"), version="v1.0.0")])
        self.assertIn("schema: plugins/0/version:", validator.errors[0])
        self.api.assert_not_called()

    def test_full_validation_does_not_require_pr_ownership(self):
        first = plugin("publisher.first")
        second = plugin("publisher.second")
        self.mock_release(first, second)
        self.write_index(self.current, [first, second])
        count = validator.validate_index(self.current, validator.DEFAULT_SCHEMA, None, None)
        self.assertEqual(count, 2)
        self.assertEqual(validator.errors, [])
        self.assertEqual(self.download.call_count, 2)


if __name__ == "__main__":
    unittest.main()
