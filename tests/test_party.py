from app.party import (
    normalize_party_settings,
    recorded_call_price,
    recorded_is_free_for_viewer,
    recorded_settings_for_media,
)


def test_party_video_override_is_used_for_pricing():
    settings = normalize_party_settings({
        'recorded_default': {'mode': 'paid', 'free_seconds': 30, 'price_multiplier_bps': 12000},
        'recorded_videos': {'42': {'mode': 'vip_free', 'free_seconds': 60, 'price_multiplier_bps': 15000}},
    })
    pricing = recorded_settings_for_media(settings, 42)
    assert pricing == {'mode': 'vip_free', 'free_seconds': 60, 'price_multiplier_bps': 15000}
    assert recorded_call_price(2400, pricing) == 3600


def test_party_video_pricing_modes():
    settings = normalize_party_settings({'recorded_default': {'mode': 'free', 'free_seconds': 0, 'price_multiplier_bps': 0}})
    pricing = recorded_settings_for_media(settings, None)
    assert recorded_is_free_for_viewer(object(), pricing)
    assert recorded_call_price(2400, pricing) == 0
