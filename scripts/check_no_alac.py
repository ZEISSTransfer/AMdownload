"""A controlled negative case derived from the signed-in account's master playlist."""
import json
import time

from catalog_metadata import CatalogParser, default_language_for_regions, normalize_regions, report_safe
from library_index import atomic_write_json
from project_paths import scoped, scoped_files


async def main(*, storefront=None, language=None):
    import music_runtime as runtime
    from creart import it
    from src.api import WebAPI
    from src.config import Config
    from src.flags import Flags
    from src.rip import Ripper
    from src.url import Song, URLType
    from src.utils import get_codec_from_codec_id
    from src.wrapper import WrapperClient
    import m3u8

    config, api, wrapper = it(Config), it(WebAPI), it(WrapperClient)
    if config.download.codecAlternative:
        raise RuntimeError('Codec alternatives must be disabled')
    regions = normalize_regions((await wrapper.status()).get("regions"))
    if not regions:
        raise RuntimeError("No Apple Music account is available")
    storefront = storefront or regions[0]
    language = language or default_language_for_regions(regions, configured_language=config.region.language,
                                                        link_region=storefront)
    source_id = '1507198415'
    master_url = await wrapper.m3u8(source_id)
    master_text = await api.download_m3u8(master_url)
    parsed = m3u8.loads(master_text, uri=master_url)
    original_count = len(parsed.playlists)
    parsed.playlists[:] = [playlist for playlist in parsed.playlists
                          if get_codec_from_codec_id(playlist.stream_info.audio) != 'alac']
    removed = original_count - len(parsed.playlists)
    if not removed or not parsed.playlists:
        raise RuntimeError('The negative fixture is not meaningful')
    fixture = parsed.dumps()
    fixture_url = 'https://fixture.invalid/no-alac-master.m3u8'
    attempts = []
    async def fixture_download(url):
        if url != fixture_url:
            attempts.append('unexpected_media_request')
            raise AssertionError('No audio or media-playlist request is allowed in the negative test')
        attempts.append('master_only')
        return fixture
    api.download_m3u8 = fixture_download
    # Keep this process-only fixture separate from real output and quality reports.
    output = scoped(runtime.ROOT / "tmp" / "no-alac-controlled-output", runtime.ROOT / "tmp")
    config.download.dirPathFormat = output.as_posix()+'/{album_artist}/{album}'
    config.download.saveCover = False
    config.download.saveLyrics = False
    ripper = Ripper()
    async def fixture_master(task,codec,metadata):
        return fixture_url
    ripper._get_m3u8_url = fixture_master
    captured=[]
    register=ripper.download_manager.register_task
    async def capture(task):
        captured.append(task)
        await register(task)
    ripper.download_manager.register_task=capture
    await ripper.rip_song(Song(id=source_id, storefront=storefront, url="", type=URLType.Song), "alac",
                          Flags(force_save=True, language=language), timeout_sec=60)
    task=captured[-1]
    files = list(scoped_files(output, "*"))
    result={'controlled_fixture':True,'real_catalog_negative':False,'source_song_id':source_id,
            'storefront':storefront,'account_regions':regions,'requested_language':language,'signed_urls_saved':False,
            'alac_variants_removed':removed,'retained_codecs':[get_codec_from_codec_id(p.stream_info.audio) for p in parsed.playlists],
            'status':str(task.status),'error_type':type(task.error).__name__ if task.error else None,
            'playlist_requests':attempts,'audio_files_created':sum(p.is_file() for p in files),
            'codec_alternatives_enabled':config.download.codecAlternative,
            'checked_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
    result['passed']=(result['status']=='FAILED' and result['error_type']=='CodecNotFoundException'
                      and attempts==['master_only'] and result['audio_files_created']==0)
    report = scoped(runtime.ROOT / "reports" / "strict-no-alac-controlled.json", runtime.ROOT / "reports")
    result = report_safe(result)
    atomic_write_json(report, result)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return result['passed']


if __name__=='__main__':
    parser = CatalogParser(description=__doc__)
    parser.add_catalog_options()
    args = parser.parse_args()
    try:
        import music_runtime as runtime

        runtime.install_safe_logger()
        runtime.upstream.loop.set_exception_handler(lambda loop, context: None)
        raise SystemExit(0 if runtime.run(main(storefront=args.storefront, language=args.language)) else 1)
    except Exception as error:
        raise SystemExit(f"Controlled ALAC check stopped ({type(error).__name__}).") from None
