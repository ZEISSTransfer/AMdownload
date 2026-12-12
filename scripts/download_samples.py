"""Download at most three explicitly selected tracks into staging."""
import asyncio
import json
import time

from catalog_metadata import CatalogParser, default_language_for_regions, normalize_regions, report_safe
from library_index import atomic_write_json
from music_qa import report_fields
from project_paths import scoped
from validate_audio import quality_spec


async def main(ids, *, storefront=None, language=None):
    import music_runtime as runtime
    from creart import it
    from src.config import Config
    from src.flags import Flags
    from src.rip import Ripper
    from src.url import Song, URLType
    from src.wrapper import WrapperClient

    config = it(Config)
    if config.download.codecAlternative or config.download.alacFix or not config.download.failedSongNotPassIntegrityCheck:
        raise RuntimeError('Strict ALAC integrity settings are required')
    regions = normalize_regions((await it(WrapperClient).status()).get("regions"))
    if not regions:
        raise RuntimeError("No Apple Music account is available")
    storefront = storefront or regions[0]
    language = language or default_language_for_regions(regions, configured_language=config.region.language,
                                                        link_region=storefront)
    ripper = Ripper()
    tasks = []
    register = ripper.download_manager.register_task
    async def capture(task):
        tasks.append(task)
        await register(task)
    ripper.download_manager.register_task = capture
    reports = runtime.ROOT / "reports"
    directory = scoped(reports / "downloads", reports)
    all_passed = True
    for song_id in ids:
        quality_path = scoped(reports / "quality" / f"{song_id}.json", reports)
        quality = report_fields(json.loads(quality_path.read_text(encoding="utf-8-sig")))
        quality_spec(quality)
        if (quality.get("song_id") != song_id
                or (quality.get("catalog_region") or quality["storefront"]) != storefront
                or str(quality.get("requested_language")).lower() != str(language).lower()):
            raise RuntimeError("Refresh source QA for this song, storefront and language")
        began = time.monotonic()
        print(json.dumps({'song_id':song_id,'stage':'download_requested','codec':'alac','signed_urls_saved':False}), flush=True)
        song = Song(id=song_id, storefront=storefront, url="", type=URLType.Song)
        await asyncio.wait_for(ripper.rip_song(song, "alac", Flags(language=language), timeout_sec=300), timeout=360)
        task = next(task for task in reversed(tasks) if task.adamId == song_id)
        result = {'song_id':song_id,'storefront':storefront,'account_regions':regions,'requested_language':language,
                  'signed_urls_saved':False,'status':str(task.status),
                  'error_type':type(task.error).__name__ if task.error else None,
                  'elapsed_seconds':round(time.monotonic()-began,2),
                  'expected_alac':quality['selected_alac'],
                  'checked_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
                  'downloaded_bytes':task.downloaded_bytes,'automatic_alac_repair':False}
        if task.m3u8Info:
            result['selected_codec_id']=task.m3u8Info.codec_id
            result['selected_bit_depth']=task.m3u8Info.bit_depth
            result['selected_sample_rate']=task.m3u8Info.sample_rate
        if str(task.status) == 'DONE' and task.metadata:
            from src import rip
            final, _ = rip.prepare_paths("alac", task.metadata, create=False)
            final = scoped(final, runtime.ROOT / "staging")
            result['file']=str(final)
            result['bytes']=final.stat().st_size
        result['expected_rejection']=not quality['selected_alac']
        result['expected_behavior_observed']=(str(task.status)=='FAILED' and not quality['selected_alac']
                                               and result['error_type'] == 'CodecNotFoundException') or (
            str(task.status)=='DONE' and bool(quality['selected_alac']) and result.get('selected_codec_id')==quality['selected_alac']['codec_id'])
        all_passed &= result['expected_behavior_observed']
        result = report_safe(result)
        atomic_write_json(scoped(directory / f"{song_id}.json", directory), result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
    return all_passed


if __name__=='__main__':
    parser = CatalogParser()
    parser.add_argument('song_ids',nargs='+')
    parser.add_catalog_options()
    args=parser.parse_args()
    if len(args.song_ids)>3 or any(not value.isascii() or not value.isdecimal() for value in args.song_ids):
        raise SystemExit('Provide one to three numeric test-song IDs')
    try:
        import music_runtime as runtime

        runtime.install_safe_logger()
        runtime.upstream.loop.set_exception_handler(lambda loop, context: None)
        raise SystemExit(0 if runtime.run(main(args.song_ids, storefront=args.storefront, language=args.language)) else 1)
    except Exception as error:
        raise SystemExit(f"Sample download stopped ({type(error).__name__}).") from None
