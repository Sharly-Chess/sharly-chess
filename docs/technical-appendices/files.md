# _Sharly Chess_ - Files and folders

| Location                         | Type              | Format        | Usage                                                                                                              |
|----------------------------------|-------------------|---------------|--------------------------------------------------------------------------------------------------------------------|
| **`sharly-chess-<version>.exe`** | **Program**       | Windows EXE   | The _Sharly Chess_ program itself                                                                                  |
| **`events/.scc`**                | **Configuration** | SQLite        | The configuration of the _Sharly Chess_ application (`scc` stands for **S**harly **C**hess **C**onfiguration)      |
| **`events/*.sce`**               | **Data**          | SQLite        | The event files (one file by event, `sce` stands for **S**harly **C**hess **E**vent)                               |
| `custom/place_cards/*/*.*`       | Custom            | Any           | The customization files (place card templates)                                                                     |
| `custom/slideshows/*/*.*`        | Custom            | Any           | The slideshows, one folder by slideshow: its properties and list of images (`slideshow.toml`) and its images (`images/*.*`) |
| `tmp/*.*`                        | Temporary         | Any           | The temporary files used by _Sharly Chess_                                                                         |
