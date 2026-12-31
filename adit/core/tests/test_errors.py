import pickle

from adit.core.errors import BatchFileContentError, IncompleteFetchError


def test_incomplete_fetch_error_survives_pickle_round_trip():
    error = IncompleteFetchError("1.2.3", 3, 4, ["1.2.3.1", "1.2.3.2"])

    restored = pickle.loads(pickle.dumps(error))

    assert isinstance(restored, IncompleteFetchError)
    assert restored.study_uid == "1.2.3"
    assert restored.missing_count == 3
    assert restored.missing_image_uids == ["1.2.3.1", "1.2.3.2"]
    assert restored.image_count == 4
    assert str(restored) == str(error)


def test_batch_file_content_error_shows_errors_of_fields_without_column():
    error = BatchFileContentError(
        mapping={"patient_id": "PatientID"},
        data=[{"patient_id": "1001", "lines": [32768]}],
        errors={0: {"lines": {0: ["Ensure this value is less than or equal to 32767."]}}},
    )

    assert str(error) == (
        "Invalid data on line 32768:\nlines - Ensure this value is less than or equal to 32767.\n"
    )
