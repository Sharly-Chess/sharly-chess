"""The SHA-256 of the files the tools and libraries are installed from. The
files end up in the application given to the users: a new version is installed
once its fingerprint is added here."""

TOOL_CHECKSUMS: dict[str, str] = {
    'https://github.com/twbs/bootstrap/releases/download/v5.3.8/bootstrap-5.3.8-dist.zip': (
        '3258c873cbcb1e2d81f4374afea2ea6437d9eee9077041073fd81dd579c5ba6b'
    ),
    'https://github.com/twbs/icons/releases/download/v1.13.2/bootstrap-icons-1.13.2.zip': (
        '37d3a6afa8156002ad14d93c3e9b5efcd2744a6982995566c8f754fc10d18832'
    ),
    'https://registry.npmjs.org/bootstrap5-toggle/-/bootstrap5-toggle-5.3.3.tgz': (
        '876f42ebfa6faddddd547315b9e9a9888ef877d05667a427a381e701506ffd20'
    ),
    'https://github.com/SortableJS/Sortable/archive/refs/tags/1.15.7.zip': (
        '319d6dccac2d077f485737ffc7a2d865c4e08f338c7dba5e0024f2b9c980ea5f'
    ),
    'https://github.com/Mobius1/Selectable/archive/refs/tags/0.22.0.zip': (
        '3e3bef13cbc30722432bb55a85c1dd0673a68a2029a314dc1b5bc57ab117d4f7'
    ),
    'https://github.com/patrick-steele-idem/morphdom/archive/refs/tags/v2.7.8.zip': (
        'bbda5c2c1d38b07cacab98b59702b6a789c693c2fbad918aa1e5d2793a9d66fb'
    ),
    'https://github.com/select2/select2/archive/refs/tags/4.0.13.zip': (
        '3f9fe7b61af2050e2758d33885f3d67fe8090cf7018933c0cd4593684f2f0157'
    ),
    'https://github.com/t1m0n/air-datepicker/archive/refs/tags/v3.6.0.zip': (
        '3db0dacc6322cf3f584284d8c8e794ae53ef875800e9c8fcc9ececeb5af97cf1'
    ),
    'https://github.com/kimmobrunfeldt/progressbar.js/archive/refs/tags/1.1.1.zip': (
        'f41818d5ac75b00d6664a24ca3c3a8490c55830f4dbabe910e1bec467b9ad71f'
    ),
    'https://cdn.jsdelivr.net/npm/select2-bootstrap-5-theme@1.3.0/dist/select2-bootstrap-5-theme.min.css': (
        '5cb35411fccf18705e4ad112d836cb514459ddeefddc169b970cc99588fa5b64'
    ),
    'https://code.jquery.com/jquery-3.7.1.min.js': (
        'fc9a93dd241f6b045cbff0481cf4e1901becd0e12fb45166a8f17f95823f0b1a'
    ),
    'https://unpkg.com/htmx.org@2.0.11/dist/htmx.min.js': (
        'd6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717'
    ),
    'https://unpkg.com/htmx-ext-remove-me@2.0.2': (
        '4b7d62d6f14346b21258c5d947f7f2d35468e26c0dced67faef797aff164c277'
    ),
    'https://unpkg.com/htmx-ext-multi-swap@2.0.2': (
        'e291411809540d138ccb098af67689995bb13f3dc4b0e3a9dfe8d52cdf80a041'
    ),
    'https://unpkg.com/htmx-ext-ws@2.0.4': (
        '896afc2936ded7a56373edf16ce75b0fe9bf49c03d1f55aee9baa94cb87c8d3e'
    ),
    'https://github.com/Sharly-Chess/bbpPairings/releases/download/v6.0.0-sc10/bbpPairings-Windows.zip': (
        '9d3a8d0d33770540807361f2034b92d062db202da3aef2bc9f531aead2570aa1'
    ),
    'https://github.com/Sharly-Chess/bbpPairings/releases/download/v6.0.0-sc10/bbpPairings-macOS.zip': (
        'c81aff935f18013c09ab96eccf5fdad5715702353a1b883c91c9e016a1372e66'
    ),
    'https://github.com/Sharly-Chess/bbpPairings/releases/download/v6.0.0-sc10/bbpPairings-Linux-ARM64.zip': (
        'bcf8c8302822af9e4260dc3607a844142bdd82d50c8ad4d4af6f4f6fb84996cf'
    ),
    'https://github.com/Sharly-Chess/bbpPairings/releases/download/v6.0.0-sc10/bbpPairings-Linux-x86_64.zip': (
        '83eabc48e1ef3bfb8aa15912e6fb87594e437701308aab1d3bc3cbdede3f29fb'
    ),
    'https://github.com/Sharly-Chess/papi-converter/releases/download/v1.4.0/papi-converter-windows.zip': (
        '8039994e96912cc847449f8fab0653ca236b34d24d7d84d5d4889bc372c5f187'
    ),
    'https://github.com/Sharly-Chess/papi-converter/releases/download/v1.4.0/papi-converter-mac.tar.gz': (
        'd430cfd6f1090cdac1d857bd60eacdc1cd066d8cd77794e32deea1b0a67d4272'
    ),
    'https://github.com/Sharly-Chess/papi-converter/releases/download/v1.4.0/papi-converter-linux-arm64.tar.gz': (
        'bd8ab59726ca12c10da875608c000d638b42f0134a2d861d0c9b1be2e77e93b5'
    ),
    'https://github.com/Sharly-Chess/papi-converter/releases/download/v1.4.0/papi-converter-linux-x86_64.tar.gz': (
        '49fe003c2070860a916c5f32ec1c47a40d6a35233b072619dc004ff4f614be23'
    ),
}
