from reportflow.repositories import (
    ArtifactNotFound,
    GenerationJobNotFound,
    ImageAssetNotFound,
    RecordNotFound,
    TemplateNotFound,
    TemplateVersionNotFound,
    TenantNotFound,
)


def test_record_not_found_taxonomy_has_stable_types_and_messages():
    expected = {
        TemplateNotFound: "模板不存在",
        TemplateVersionNotFound: "模板版本不存在",
        ImageAssetNotFound: "图片资产不存在或已过期",
        TenantNotFound: "租户不存在",
        GenerationJobNotFound: "生成任务不存在",
        ArtifactNotFound: "产物不存在",
    }
    for error_type, message in expected.items():
        error = error_type()
        assert isinstance(error, RecordNotFound)
        assert str(error) == message
