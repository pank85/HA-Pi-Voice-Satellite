from ha_pi_voice_satellite.pipeline import spoken_text


def test_spoken_markdown_preserves_greek_and_link_labels():
    assert spoken_text('# Τίτλος\n- **Γεια** *σου* [κόσμε](https://example.com) `κώδικας`') == 'Τίτλος\nΓεια σου κόσμε κώδικας'


def test_spoken_markdown_leaves_snake_case_and_urls_alone():
    text = 'χρησιμοποίησε foo_bar_baz και https://example.com/a_b_c?x=1_2'
    assert spoken_text(text) == text


def test_spoken_markdown_strips_underscore_emphasis():
    assert spoken_text('_πλάγιο_ και __έντονο__ και foo_bar_baz') == 'πλάγιο και έντονο και foo_bar_baz'
