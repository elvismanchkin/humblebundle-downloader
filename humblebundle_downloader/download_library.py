import os
import re
import sys
import json
import time
import parsel
import logging
import datetime
import requests
import http.cookiejar

logger = logging.getLogger(__name__)

_ARCHIVE_EXTS = (".tar.gz", ".tgz", ".zip", ".7z", ".rar")


def _clean_name(dirty_str):
    allowed_chars = (" ", "_", ".", "-", "[", "]")
    clean = []
    for c in dirty_str.replace("+", "_").replace(":", " -"):
        if c.isalpha() or c.isdigit() or c in allowed_chars:
            clean.append(c)

    return "".join(clean).strip().rstrip(".")


def _strip_humble_prefix(name):
    s = re.sub(r"^humble\b[^:]*?:\s*", "", name.strip(), flags=re.IGNORECASE)
    s = re.sub(
        r"^humble\s+(?:tech\s+)?(?:book|software|comics?|games?|music|audio)\s+bundle\s+",
        "",
        s,
        flags=re.IGNORECASE,
    )
    return s


def _flat_bundle_name(dirty_str):
    name = _strip_humble_prefix(dirty_str).lower()
    name = name.replace("/", " ").replace("\\", " ").replace(":", " ")
    allowed_chars = ("_", "-", "&", "'", "!", ",", ".")
    clean = []
    for c in name:
        if c.isalnum() or c in allowed_chars:
            clean.append(c)
        elif c.isspace():
            clean.append("_")
    result = re.sub(r"_+", "_", "".join(clean)).strip("_").rstrip(".")
    return result or "unnamed_bundle"


def _canonical_key(name):
    stripped = _strip_humble_prefix(name).lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", stripped)


def _format_bytes(num_bytes):
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0


class DownloadLibrary:
    def __init__(
        self,
        library_path,
        cookie_path=None,
        cookie_auth=None,
        progress_bar=False,
        ext_include=None,
        ext_exclude=None,
        platform_include=None,
        purchase_keys=None,
        trove=False,
        update=False,
        flat_layout=False,
        skip_existing=False,
        dry_run=False,
    ):
        self.library_path = library_path
        self.progress_bar = progress_bar
        self.ext_include = (
            [] if ext_include is None else list(map(str.lower, ext_include))
        )
        self.ext_exclude = (
            [] if ext_exclude is None else list(map(str.lower, ext_exclude))
        )

        if platform_include is None or "all" in platform_include:
            # if 'all', then do not need to use this check
            platform_include = []
        self.platform_include = list(map(str.lower, platform_include))

        self.purchase_keys = purchase_keys
        self.trove = trove
        self.update = update
        self.flat_layout = flat_layout
        self.skip_existing = skip_existing
        self.dry_run = dry_run
        self._existing_dirs_exact = {}
        self._existing_dirs_canonical = {}
        self._stats = {
            "bundles_existing": 0,
            "bundles_new": 0,
            "files_to_download": 0,
            "bytes_to_download": 0,
            "files_skipped_cache": 0,
            "files_skipped_disk": 0,
        }

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            }
        )
        self._v2_sign_action_id = None
        if cookie_path:
            try:
                cookie_jar = http.cookiejar.MozillaCookieJar(cookie_path)
                cookie_jar.load()
                self.session.cookies = cookie_jar
            except http.cookiejar.LoadError:
                # Still support the original cookie method (and bare _simpleauth_sess value)
                with open(cookie_path, "r") as f:
                    raw_cookie = f.read().strip()
                if raw_cookie and not re.match(r"^[A-Za-z0-9_-]+=", raw_cookie):
                    raw_cookie = "_simpleauth_sess={}".format(raw_cookie)
                self.session.headers.update({"cookie": raw_cookie})
        elif cookie_auth:
            self.session.headers.update(
                {"cookie": "_simpleauth_sess={}".format(cookie_auth)}
            )

    def _index_existing_dirs(self):
        self._existing_dirs_exact = {}
        self._existing_dirs_canonical = {}
        if not os.path.isdir(self.library_path):
            return
        for entry in sorted(os.listdir(self.library_path)):
            full = os.path.join(self.library_path, entry)
            if os.path.isdir(full) and not entry.startswith("."):
                self._existing_dirs_exact[entry.lower()] = entry
                canon = _canonical_key(entry)
                if canon and canon not in self._existing_dirs_canonical:
                    self._existing_dirs_canonical[canon] = entry

    def _resolve_bundle_folder(self, human_name):
        if not self.flat_layout:
            return _clean_name(human_name), False
        flat_name = _flat_bundle_name(human_name)
        if flat_name in self._existing_dirs_exact:
            return self._existing_dirs_exact[flat_name], True
        canon = _canonical_key(human_name)
        if canon in self._existing_dirs_canonical:
            return self._existing_dirs_canonical[canon], True
        return flat_name, False

    def _existing_file_on_disk(self, local_folder, local_filename):
        local_file = os.path.join(local_folder, local_filename)
        if os.path.isfile(local_file) and os.path.getsize(local_file) > 0:
            return "file"
        lower_name = local_filename.lower()
        for ext in _ARCHIVE_EXTS:
            if lower_name.endswith(ext):
                stem = local_filename[: -len(ext)]
                if stem and os.path.isdir(os.path.join(local_folder, stem)):
                    return "extracted_dir"
                break
        return None

    def start(self):
        self.cache_file = os.path.join(self.library_path, ".cache.json")
        self.cache_data = self._load_cache_data(self.cache_file)
        if self.flat_layout:
            self._index_existing_dirs()

        if self.trove is True:
            logger.info("Only checking the Humble Trove...")
            for product in self._get_trove_products():
                title = _clean_name(product["human-name"])
                self._process_trove_product(title, product)
        elif self.purchase_keys:
            for order_id in self.purchase_keys:
                if re.match(
                    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
                    order_id,
                    re.I,
                ):
                    self._process_v2_bundle(order_id)
                else:
                    self._process_order_id(order_id)
        else:
            mode, items = self._discover_library()
            if mode == "v2":
                logger.info(
                    "Found {count} bundles via Humble Bundle v2 library".format(
                        count=len(items)
                    )
                )
                for bundle in items:
                    self._process_v2_bundle(bundle["id"], bundle.get("title"))
            else:
                for order_id in items:
                    self._process_order_id(order_id)

        if self.dry_run:
            logger.info(
                "Dry-run summary: {existing} existing bundles, {new} new bundles | "
                "To download: {dl_files} files ({dl_size}) | "
                "Skipped: {disk} on disk, {cache} in cache".format(
                    existing=self._stats["bundles_existing"],
                    new=self._stats["bundles_new"],
                    dl_files=self._stats["files_to_download"],
                    dl_size=_format_bytes(self._stats["bytes_to_download"]),
                    disk=self._stats["files_skipped_disk"],
                    cache=self._stats["files_skipped_cache"],
                )
            )

    def _get_trove_download_url(self, machine_name, web_name):
        try:
            sign_r = self.session.post(
                "https://www.humblebundle.com/api/v1/user/download/sign",
                data={
                    "machine_name": machine_name,
                    "filename": web_name,
                },
            )
        except Exception:
            logger.error(
                "Failed to get download url for trove product {title}".format(
                    title=web_name
                )
            )
            return None

        logger.debug("Signed url response {sign_r}".format(sign_r=sign_r))
        if sign_r.json().get("_errors") == "Unauthorized":
            logger.critical("Your account does not have access to the Trove")
            sys.exit()
        signed_url = sign_r.json()["signed_url"]
        logger.debug("Signed url {signed_url}".format(signed_url=signed_url))
        return signed_url

    def _process_trove_product(self, title, product):
        for platform, download in product["downloads"].items():
            # Sometimes the name has a dir in it
            # Example is "Broken Sword 5 - the Serpent's Curse"
            # Only the windows file has a dir like
            # "revolutionsoftware/BS5_v2.2.1-win32.zip"
            if self._should_download_platform(platform) is False:
                logger.info(
                    "Skipping {platform} for {product_title}".format(
                        platform=platform, product_title=title
                    )
                )
                continue

            web_name = download["url"]["web"].split("/")[-1]
            if self._should_download_file_by_ext_and_log(web_name) is False:
                continue

            cache_file_key = "trove:{name}".format(name=web_name)
            file_info = {
                "uploaded_at": (
                    download.get("uploaded_at")
                    or download.get("timestamp")
                    or product.get("date_added", "0")
                ),
                "md5": download.get("md5", "UNKNOWN_MD5"),
            }
            cache_file_info = self.cache_data.get(cache_file_key, {})

            if cache_file_info != {} and self.update is not True:
                # Do not care about checking for updates at this time
                continue

            if file_info["uploaded_at"] != cache_file_info.get(
                "uploaded_at"
            ) and file_info["md5"] != cache_file_info.get("md5"):
                product_folder = os.path.join(self.library_path, "Humble Trove", title)
                # Create directory to save the files to
                try:
                    os.makedirs(product_folder)
                except OSError:
                    pass
                local_filename = os.path.join(
                    product_folder,
                    web_name,
                )
                signed_url = self._get_trove_download_url(
                    download["machine_name"],
                    web_name,
                )
                if signed_url is None:
                    # Failed to get signed url. Error logged in fn
                    continue

                try:
                    product_r = self.session.get(signed_url, stream=True)
                except Exception:
                    logger.error(
                        "Failed to get trove product {title}".format(title=web_name)
                    )
                    continue

                if "uploaded_at" in cache_file_info:
                    uploaded_at = time.strftime(
                        "%Y-%m-%d", time.localtime(int(cache_file_info["uploaded_at"]))
                    )
                else:
                    uploaded_at = None

                self._process_download(
                    product_r,
                    cache_file_key,
                    file_info,
                    local_filename,
                    rename_str=uploaded_at,
                )

    def _get_trove_products(self):
        trove_products = []
        idx = 0
        trove_base_url = "https://www.humblebundle.com/client/catalog?index={idx}"
        while True:
            logger.debug(
                "Collecting trove product data from api pg:{idx} ...".format(idx=idx)
            )
            trove_page_url = trove_base_url.format(idx=idx)
            try:
                trove_r = self.session.get(trove_page_url)
            except Exception:
                logger.error("Failed to get products from Humble Trove")
                return []

            page_content = trove_r.json()

            if len(page_content) == 0:
                break

            trove_products.extend(page_content)
            idx += 1

        return trove_products

    def _process_order_id(self, order_id):
        order_url = "https://www.humblebundle.com/api/v1/order/{order_id}?all_tpkds=true".format(
            order_id=order_id
        )
        try:
            order_r = self.session.get(
                order_url,
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                },
            )
        except Exception:
            logger.error("Failed to get order key {order_id}".format(order_id=order_id))
            return

        logger.debug("Order request: {order_r}".format(order_r=order_r))
        if order_r.status_code != 200:
            logger.error(
                "Order {order_id} returned status {status}".format(
                    order_id=order_id, status=order_r.status_code
                )
            )
            return
        order = order_r.json()
        human_name = order["product"]["human_name"]
        bundle_title, matched_existing = self._resolve_bundle_folder(human_name)
        if matched_existing:
            self._stats["bundles_existing"] += 1
        else:
            self._stats["bundles_new"] += 1
        tag = "EXISTING" if matched_existing else "NEW"
        logger.info(
            "Checking bundle [{tag}] ({order_id}): {bundle_title} <- {human_name}".format(
                tag=tag,
                order_id=order_id,
                bundle_title=bundle_title,
                human_name=human_name,
            )
        )
        for product in order["subproducts"]:
            self._process_product(order_id, bundle_title, product)

    def _rename_old_file(self, local_filename, append_str):
        # Check if older file exists, if so rename
        if os.path.isfile(local_filename) is True:
            filename_parts = local_filename.rsplit(".", 1)
            new_name = "{name}_{append_str}.{ext}".format(
                name=filename_parts[0], append_str=append_str, ext=filename_parts[1]
            )
            os.rename(local_filename, new_name)
            logger.info("Renamed older file to {new_name}".format(new_name=new_name))

    def _process_product(self, order_id, bundle_title, product):
        product_title = _clean_name(product["human_name"])
        # Get all types of download for a product
        for download_type in product["downloads"]:
            if self._should_download_platform(download_type["platform"]) is False:
                logger.info(
                    "Skipping {platform} for {product_title}".format(
                        platform=download_type["platform"], product_title=product_title
                    )
                )
                continue

            if self.flat_layout:
                product_folder = os.path.join(self.library_path, bundle_title)
            else:
                product_folder = os.path.join(
                    self.library_path, bundle_title, product_title
                )

            # Download each file type of a product
            for file_type in download_type["download_struct"]:
                try:
                    if "url" in file_type and "web" in file_type["url"]:
                        # downloadable URL
                        url = file_type["url"]["web"]

                        url_filename = url.split("?")[0].split("/")[-1]

                        if (
                            self._should_download_file_by_ext_and_log(url_filename)
                            is False
                        ):
                            continue

                        cache_file_key = order_id + ":" + url_filename
                        try:
                            self._check_cache_and_download(
                                cache_file_key,
                                url,
                                product_folder,
                                url_filename,
                                expected_size=file_type.get("file_size"),
                            )
                        except FileExistsError:
                            continue
                        except Exception:
                            logger.exception("Failed to download {url}".format(url=url))
                    elif "asm_config" in file_type:
                        # asm.js game playable directly in the browser
                        game_name = file_type["asm_config"]["display_item"]
                        local_folder = os.path.join(product_folder, game_name)
                        if self.dry_run:
                            logger.info(
                                "[DRY-RUN] Would download asm.js game: {local_folder}".format(
                                    local_folder=local_folder
                                )
                            )
                            continue
                        # Create directory to save the files to
                        try:
                            os.makedirs(local_folder, exist_ok=True)  # noqa: E701
                        except OSError:
                            pass  # noqa: E701

                        # get the HTML file that presents the game, used in the Humble web interface iframe
                        asmjs_html_filename = game_name + ".html"
                        asmjs_local_html_filename = game_name + ".local.html"
                        cache_file_key = order_id + ":" + asmjs_html_filename
                        # game_name might be "game" or "game_asm" but the path to the file here always uses the "game_asm" version
                        game_asm_name = file_type["asm_manifest"]["asmFile"].split("/")[
                            2
                        ]
                        asmjs_url = (
                            "https://www.humblebundle.com/play/asmjs/"
                            + game_asm_name
                            + "/"
                            + order_id
                        )

                        if (
                            self._should_download_file_by_ext_and_log(
                                asmjs_html_filename
                            )
                            is False
                        ):
                            continue

                        downloaded = False
                        try:
                            downloaded = self._check_cache_and_download(
                                cache_file_key,
                                asmjs_url,
                                local_folder,
                                asmjs_html_filename,
                            )
                        except FileExistsError:
                            pass  # we should download the asm/data files even if the html file was previously downloaded
                        except Exception:
                            logger.exception(
                                "Failed to download {asmjs_url}".format(
                                    asmjs_url=asmjs_url
                                )
                            )
                            continue

                        # read from the html file a version of file_type['asm_manifest'] with HMAC/etc auth params on the URLs
                        with open(
                            os.path.join(local_folder, asmjs_html_filename), "r"
                        ) as asmjs_html:
                            asmjs_page = parsel.Selector(text=asmjs_html.read())
                            asm_player_data_text = asmjs_page.css(
                                "#webpack-asm-player-data::text"
                            ).get()  # noqa: E501
                            asm_player_data = json.loads(asm_player_data_text)

                        if downloaded:
                            # create the local playable version of the html file
                            # by replacing remote manifest URLs with the local filename
                            try:
                                with open(
                                    os.path.join(local_folder, asmjs_html_filename), "r"
                                ) as asmjs_html:
                                    with open(
                                        os.path.join(
                                            local_folder, asmjs_local_html_filename
                                        ),
                                        "w",
                                    ) as asmjs_local_html:
                                        for line in asmjs_html:
                                            for (
                                                local_filename,
                                                remote_file,
                                            ) in asm_player_data["asmOptions"][
                                                "manifest"
                                            ].items():
                                                line = line.replace(
                                                    f'"{local_filename}": "{remote_file}"',
                                                    f'"{local_filename}": "{local_filename}"',
                                                )
                                            asmjs_local_html.write(line)
                            except Exception:
                                logger.exception(
                                    "Failed to create local version of {asmjs_html_filename}".format(
                                        asmjs_html_filename=asmjs_html_filename
                                    )
                                )

                        # TODO deduplicate these files? Osmos example has 3 unique files and 2 dupes with different names
                        for local_filename, remote_file in asm_player_data[
                            "asmOptions"
                        ]["manifest"].items():
                            cache_file_key = (
                                order_id + ":" + game_name + ":" + local_filename
                            )
                            try:
                                self._check_cache_and_download(
                                    cache_file_key,
                                    remote_file,
                                    local_folder,
                                    local_filename,
                                )
                            except FileExistsError:
                                continue
                            except Exception:
                                logger.exception(
                                    "Failed to download {url}".format(url=url)
                                )
                                continue

                    elif "external_link" in file_type:
                        logger.info(
                            "External url found: {bundle_title}/{product_title} : {url}".format(
                                bundle_title=bundle_title,
                                product_title=product_title,
                                url=file_type["external_link"],
                            )
                        )

                    else:
                        logger.info(
                            "No downloadable url(s) found: {bundle_title}/{product_title}".format(
                                bundle_title=bundle_title, product_title=product_title
                            )
                        )
                        logger.info(file_type)
                        continue
                except Exception:
                    logger.exception(
                        "Failed to download this 'file':\n{file_type}".format(
                            file_type=file_type
                        )
                    )
                    continue

    def _update_cache_data(self, cache_file_key, file_info):
        self.cache_data[cache_file_key] = file_info
        # Update cache file with newest data so if the script
        # quits it can keep track of the progress
        # Note: Only safe because of single thread,
        # need to change if refactor to multi threading
        with open(self.cache_file, "w") as outfile:
            json.dump(
                self.cache_data,
                outfile,
                sort_keys=True,
                indent=4,
            )

    def _check_cache_and_download(
        self,
        cache_file_key,
        remote_file,
        local_folder,
        local_filename,
        expected_size=None,
    ):
        cache_file_info = self.cache_data.get(cache_file_key, {})

        if cache_file_info != {} and self.update is not True:
            # Do not care about checking for updates at this time
            self._stats["files_skipped_cache"] += 1
            raise FileExistsError

        if self.skip_existing and self.update is not True:
            existing_reason = self._existing_file_on_disk(local_folder, local_filename)
            if existing_reason is not None:
                self._stats["files_skipped_disk"] += 1
                logger.debug(
                    "Skipping existing ({reason}): {path}".format(
                        reason=existing_reason,
                        path=os.path.join(local_folder, local_filename),
                    )
                )
                if not self.dry_run:
                    self._update_cache_data(
                        cache_file_key, {"existing_on_disk": existing_reason}
                    )
                raise FileExistsError

        local_file = os.path.join(local_folder, local_filename)
        if self.dry_run:
            self._stats["files_to_download"] += 1
            if expected_size:
                self._stats["bytes_to_download"] += int(expected_size)
            size_str = _format_bytes(expected_size) if expected_size else "unknown size"
            logger.info(
                "[DRY-RUN] Would download: {local_file} ({size})".format(
                    local_file=local_file, size=size_str
                )
            )
            return False

        try:
            remote_file_r = self.session.get(remote_file, stream=True)
        except Exception:
            logger.exception(
                "Failed to download {remote_file}".format(remote_file=remote_file)
            )
            return False

        # Check to see if the file still exists
        if remote_file_r.status_code != 200:
            logger.debug(
                "File unavailable {remote_file} status code {status_code}".format(
                    remote_file=remote_file, status_code=remote_file_r.status_code
                )
            )
            return False

        logger.debug(
            "Item request: {remote_file_r}, Url: {remote_file}".format(
                remote_file_r=remote_file_r, remote_file=remote_file
            )
        )
        file_info = {}
        if "Last-Modified" in remote_file_r.headers:
            file_info["url_last_modified"] = remote_file_r.headers["Last-Modified"]
            if file_info["url_last_modified"] == cache_file_info.get(
                "url_last_modified"
            ):
                return False
        if "url_last_modified" in cache_file_info:
            last_modified = datetime.datetime.strptime(
                cache_file_info["url_last_modified"], "%a, %d %b %Y %H:%M:%S %Z"
            ).strftime("%Y-%m-%d")
        else:
            last_modified = None

        # Create directory to save the file to, which might not exist if there's a subdirectory included
        try:
            os.makedirs(os.path.dirname(local_file), exist_ok=True)  # noqa: E701
        except OSError:
            raise  # noqa: E701

        return self._process_download(
            remote_file_r,
            cache_file_key,
            file_info,
            local_file,
            rename_str=last_modified,
        )

    def _process_download(
        self, open_r, cache_file_key, file_info, local_filename, rename_str=None
    ):
        try:
            if rename_str:
                self._rename_old_file(local_filename, rename_str)

            self._download_file(open_r, local_filename)

        except (Exception, KeyboardInterrupt) as e:
            if self.progress_bar:
                # Do not overwrite the progress bar on next print
                print()
            logger.error(
                "Failed to download file {local_filename}".format(
                    local_filename=local_filename
                )
            )

            # Clean up broken downloaded file
            try:
                os.remove(local_filename)
            except OSError:
                pass

            if type(e).__name__ == "KeyboardInterrupt":
                sys.exit()

            return False

        else:
            if self.progress_bar:
                # Do not overwrite the progress bar on next print
                print()
            if "url_last_modified" not in file_info:
                # no Last-Modified header so we set the time of the current download
                # this will result in the file not being re-downloaded by default later
                file_info["url_last_modified"] = datetime.datetime.now().strftime(
                    "%a, %d %b %Y %H:%M:%S %Z"
                )
            self._update_cache_data(cache_file_key, file_info)
            return True

        finally:
            # Since its a stream connection, make sure to close it
            open_r.close()

    def _download_file(self, product_r, local_filename):
        logger.info(
            "Downloading: {local_filename}".format(local_filename=local_filename)
        )

        with open(local_filename, "wb") as outfile:
            total_length = product_r.headers.get("content-length")
            if total_length is None:  # no content length header
                dl = 0
                for data in product_r.iter_content(chunk_size=4096):
                    dl += len(data)
                    outfile.write(data)
                    if self.progress_bar:
                        print(
                            "\t{dl}".format(dl=dl),
                            end="\r",
                        )
            else:
                dl = 0
                total_length = int(total_length)
                for data in product_r.iter_content(chunk_size=4096):
                    dl += len(data)
                    outfile.write(data)
                    pb_width = 50
                    done = int(pb_width * dl / total_length)
                    if self.progress_bar:
                        print(
                            "\t{percent}% [{filler}{space}]".format(
                                percent=int(done * (100 / pb_width)),
                                filler="=" * min(max(done, 0), pb_width),
                                space=" " * min(max((pb_width - done), 0), pb_width),
                            ),
                            end="\r",
                        )

                if dl < total_length:
                    raise ValueError("Download did not complete")
                if dl > total_length:
                    print()
                    logger.warn("Downloaded more content than expected")

    def _load_cache_data(self, cache_file):
        try:
            with open(cache_file, "r") as f:
                cache_data = json.load(f)
        except FileNotFoundError:
            cache_data = {}

        return cache_data

    @staticmethod
    def _extract_rsc_payload(html):
        pushes = re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', html)
        parts = []
        for p in pushes:
            try:
                parts.append(json.loads('"' + p + '"'))
            except Exception:
                parts.append(p)
        return "".join(parts)

    @staticmethod
    def _walk_find_dicts(obj, predicate, out):
        if isinstance(obj, dict):
            if predicate(obj):
                out.append(obj)
            for v in obj.values():
                DownloadLibrary._walk_find_dicts(v, predicate, out)
        elif isinstance(obj, list):
            for v in obj:
                DownloadLibrary._walk_find_dicts(v, predicate, out)

    @classmethod
    def _parse_v2_bundle_items(cls, html):
        rsc = cls._extract_rsc_payload(html)
        bundles = []
        seen = set()
        for line in rsc.splitlines():
            if "bundleItems" not in line:
                continue
            m = re.match(r"^[0-9a-f]+:(.*)$", line)
            if not m:
                continue
            try:
                parsed = json.loads(m.group(1))
            except Exception:
                continue
            containers = []
            cls._walk_find_dicts(
                parsed,
                lambda d: isinstance(d.get("bundleItems"), list),
                containers,
            )
            for c in containers:
                for item in c["bundleItems"]:
                    if not isinstance(item, dict):
                        continue
                    bid = item.get("productEntitlementId") or item.get("id")
                    if bid and bid not in seen:
                        seen.add(bid)
                        bundles.append({"id": bid, "title": item.get("title") or bid})
        return bundles

    @classmethod
    def _parse_v2_bundle_detail(cls, html):
        rsc = cls._extract_rsc_payload(html)
        entitlements = []
        seen_ids = set()
        bundle_title = None
        for line in rsc.splitlines():
            if "downloadStruct" not in line:
                continue
            m = re.match(r"^[0-9a-f]+:(.*)$", line)
            if not m:
                continue
            try:
                parsed = json.loads(m.group(1))
            except Exception:
                continue
            found = []
            cls._walk_find_dicts(
                parsed,
                lambda d: (
                    isinstance(d.get("downloads"), list)
                    and d.get("id")
                    and d.get("title")
                    and any(
                        isinstance(x, dict) and "downloadStruct" in x
                        for x in d["downloads"]
                    )
                ),
                found,
            )
            for ent in found:
                eid = ent["id"]
                if eid not in seen_ids:
                    seen_ids.add(eid)
                    entitlements.append(ent)
            if bundle_title is None:
                titled = []
                cls._walk_find_dicts(
                    parsed,
                    lambda d: d.get("type") == "bundle" and isinstance(d.get("title"), str),
                    titled,
                )
                if titled:
                    bundle_title = titled[0]["title"]
        return bundle_title, entitlements

    def _discover_v2_sign_action_id(self, html):
        if self._v2_sign_action_id:
            return self._v2_sign_action_id
        chunks = sorted(
            set(re.findall(r"/_next/static/chunks/[a-zA-Z0-9_.-]+\.js", html))
        )
        pat = re.compile(
            r'createServerReference\)?\("([0-9a-f]{32,64})"[^)]*"getSignedUrlsForEntitlements"\)'
        )
        for ch in chunks:
            try:
                r = self.session.get("https://www.humblebundle.com" + ch, timeout=20)
            except Exception:
                continue
            m = pat.search(r.text)
            if m:
                self._v2_sign_action_id = m.group(1)
                logger.debug(
                    "Discovered getSignedUrlsForEntitlements action: {aid}".format(
                        aid=self._v2_sign_action_id
                    )
                )
                return self._v2_sign_action_id
        raise RuntimeError(
            "Could not locate getSignedUrlsForEntitlements Next-Action ID"
        )

    def _fetch_v2_signed_urls(self, bundle_id, entitlement_ids, action_id):
        signed_by_key_rel = {}
        signed_by_rel = {}
        batch_size = 20
        url = "https://www.humblebundle.com/home/library/{bid}".format(bid=bundle_id)
        for i in range(0, len(entitlement_ids), batch_size):
            batch = entitlement_ids[i : i + batch_size]
            try:
                resp = self.session.post(
                    url,
                    headers={
                        "Next-Action": action_id,
                        "Accept": "text/x-component",
                        "Content-Type": "text/plain;charset=UTF-8",
                        "Origin": "https://www.humblebundle.com",
                        "Referer": url,
                    },
                    data=json.dumps([batch]),
                    timeout=30,
                )
            except Exception:
                logger.exception(
                    "Failed to fetch signed URLs for bundle {bid}".format(bid=bundle_id)
                )
                continue
            if resp.status_code != 200:
                logger.error(
                    "Signed URL request failed ({status}) for bundle {bid}".format(
                        status=resp.status_code, bid=bundle_id
                    )
                )
                continue
            for line in resp.text.splitlines():
                if not line.startswith("1:"):
                    continue
                try:
                    payload = json.loads(line[2:])
                except Exception:
                    continue
                if not payload.get("ok"):
                    logger.error(
                        "Signed URL payload not ok for bundle {bid}: {p}".format(
                            bid=bundle_id, p=str(payload)[:200]
                        )
                    )
                    continue
                signed_map = (payload.get("data") or {}).get("signedUrls") or {}
                for _subprod, dl_keys in signed_map.items():
                    if not isinstance(dl_keys, dict):
                        continue
                    for dl_key, rel_map in dl_keys.items():
                        if not isinstance(rel_map, dict):
                            continue
                        for rel_url, full_url in rel_map.items():
                            norm_rel = rel_url.lstrip("/")
                            signed_by_key_rel[(dl_key, rel_url)] = full_url
                            signed_by_key_rel[(dl_key, norm_rel)] = full_url
                            signed_by_rel[rel_url] = full_url
                            signed_by_rel[norm_rel] = full_url
                            signed_by_rel[norm_rel.split("/")[-1]] = full_url
        return signed_by_key_rel, signed_by_rel

    def _process_v2_bundle(self, bundle_id, human_name=None):
        url = "https://www.humblebundle.com/home/library/{bid}".format(bid=bundle_id)
        try:
            r = self.session.get(url, timeout=30)
        except Exception:
            logger.exception("Failed to fetch bundle page {bid}".format(bid=bundle_id))
            return
        if r.status_code != 200:
            logger.error(
                "Bundle {bid} returned status {status}".format(
                    bid=bundle_id, status=r.status_code
                )
            )
            return

        page_title, entitlements = self._parse_v2_bundle_detail(r.text)
        human_name = human_name or page_title or bundle_id
        bundle_dir, matched_existing = self._resolve_bundle_folder(human_name)
        if matched_existing:
            self._stats["bundles_existing"] += 1
        else:
            self._stats["bundles_new"] += 1
        tag = "EXISTING" if matched_existing else "NEW"

        pending = []
        bundle_skipped_disk = 0
        bundle_skipped_cache = 0
        for ent in entitlements:
            ent_id = ent["id"]
            product_title = _clean_name(ent.get("title") or ent_id)
            for dl in ent.get("downloads") or []:
                platform = dl.get("platform") or ""
                if self._should_download_platform(platform) is False:
                    continue
                if self.flat_layout:
                    product_folder = os.path.join(self.library_path, bundle_dir)
                else:
                    product_folder = os.path.join(
                        self.library_path, bundle_dir, product_title
                    )
                dl_key = dl.get("key") or ""
                for fs in dl.get("downloadStruct") or []:
                    web_rel = (fs.get("url") or {}).get("web")
                    if not web_rel:
                        continue
                    url_filename = web_rel.split("?")[0].split("/")[-1]
                    if self._should_download_file_by_ext_and_log(url_filename) is False:
                        continue
                    cache_file_key = bundle_id + ":" + url_filename
                    cache_file_info = self.cache_data.get(cache_file_key, {})
                    if cache_file_info != {} and self.update is not True:
                        self._stats["files_skipped_cache"] += 1
                        bundle_skipped_cache += 1
                        continue
                    if self.skip_existing and self.update is not True:
                        existing_reason = self._existing_file_on_disk(
                            product_folder, url_filename
                        )
                        if existing_reason is not None:
                            self._stats["files_skipped_disk"] += 1
                            bundle_skipped_disk += 1
                            if not self.dry_run:
                                self._update_cache_data(
                                    cache_file_key,
                                    {"existing_on_disk": existing_reason},
                                )
                            continue
                    expected_size = fs.get("fileSize") or fs.get("file_size") or 0
                    pending.append(
                        {
                            "ent_id": ent_id,
                            "dl_key": dl_key,
                            "web_rel": web_rel,
                            "filename": url_filename,
                            "folder": product_folder,
                            "cache_key": cache_file_key,
                            "expected_size": int(expected_size) if expected_size else 0,
                        }
                    )

        pending_bytes = sum(p["expected_size"] for p in pending)
        logger.info(
            "Bundle [{tag}] ({bid}): {bdir} <- {hname} | "
            "to_download={dl} ({sz}), skipped_disk={sd}, skipped_cache={sc}".format(
                tag=tag,
                bid=bundle_id,
                bdir=bundle_dir,
                hname=human_name,
                dl=len(pending),
                sz=_format_bytes(pending_bytes),
                sd=bundle_skipped_disk,
                sc=bundle_skipped_cache,
            )
        )

        if not pending:
            return

        if self.dry_run:
            self._stats["files_to_download"] += len(pending)
            self._stats["bytes_to_download"] += pending_bytes
            return

        action_id = self._discover_v2_sign_action_id(r.text)
        needed_ent_ids = list(dict.fromkeys(p["ent_id"] for p in pending))
        signed_by_key_rel, signed_by_rel = self._fetch_v2_signed_urls(
            bundle_id, needed_ent_ids, action_id
        )

        for item in pending:
            rel = item["web_rel"]
            norm_rel = rel.lstrip("/")
            signed_url = (
                signed_by_key_rel.get((item["dl_key"], rel))
                or signed_by_key_rel.get((item["dl_key"], norm_rel))
                or signed_by_rel.get(rel)
                or signed_by_rel.get(norm_rel)
                or signed_by_rel.get(item["filename"])
            )
            if not signed_url:
                logger.error(
                    "No signed URL found for {fname} in bundle {bdir}".format(
                        fname=item["filename"], bdir=bundle_dir
                    )
                )
                continue
            try:
                self._check_cache_and_download(
                    item["cache_key"],
                    signed_url,
                    item["folder"],
                    item["filename"],
                    expected_size=item["expected_size"],
                )
            except FileExistsError:
                continue
            except Exception:
                logger.exception(
                    "Failed to download {fname}".format(fname=item["filename"])
                )

    def _discover_library(self):
        try:
            library_r = self.session.get(
                "https://www.humblebundle.com/home/library", timeout=30
            )
        except Exception:
            logger.exception("Failed to get list of purchases")
            return ("v1", [])

        logger.debug("Library request: " + str(library_r))
        library_page = parsel.Selector(text=library_r.text)
        user_data = (
            library_page.css("#user-home-json-data").xpath("string()").extract_first()
        )
        if user_data is not None:
            orders_json = json.loads(user_data)
            return ("v1", orders_json["gamekeys"])

        v2_bundles = self._parse_v2_bundle_items(library_r.text)
        if v2_bundles:
            return ("v2", v2_bundles)

        raise Exception("Unable to download user-data, cookies missing?")

    def _get_purchase_keys(self):
        mode, items = self._discover_library()
        if mode == "v2":
            return [b["id"] for b in items]
        return items

    def _should_download_platform(self, platform):
        platform = platform.lower()
        if self.platform_include and platform not in self.platform_include:
            return False
        return True

    def _should_download_file_by_ext_and_log(self, filename):
        if self._should_download_file_by_ext(filename) is False:
            logger.info("Skipping the file {filename}".format(filename=filename))
            return False
        return True

    def _should_download_file_by_ext(self, filename):
        ext = filename.split(".")[-1]
        return self._should_download_ext(ext)

    def _should_download_ext(self, ext):
        ext = ext.lower()
        if self.ext_include != []:
            return ext in self.ext_include
        elif self.ext_exclude != []:
            return ext not in self.ext_exclude
        return True
