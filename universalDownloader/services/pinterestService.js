const axios = require("axios");
const cheerio = require("cheerio");

async function fetchPinterestMedia(url) {
  // 1. Try Pinterest Unauth Resource API directly from Node
  const match = url.match(/\/pin\/(?:[\w-]+--)?(\d+)/);
  if (match) {
    const pinId = match[1];
    try {
      const apiUrl = "https://www.pinterest.com/resource/PinResource/get/";
      const resp = await axios.get(apiUrl, {
        params: {
          data: JSON.stringify({
            options: {
              field_set_key: "unauth_react_main_pin",
              id: pinId,
            },
          }),
        },
        headers: {
          "X-Pinterest-PWS-Handler": "www/[username].js",
          "User-Agent":
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        },
        timeout: 8000,
      });

      if (resp.status === 200 && resp.data && resp.data.resource_response) {
        const pinData = resp.data.resource_response.data || {};
        const title = pinData.title || pinData.grid_title || "";
        const downloads = [];

        // Check videos in videos.video_list
        let videoList = pinData.videos?.video_list;
        if (!videoList && pinData.story_pin_data) {
          const pages = pinData.story_pin_data.pages || [];
          for (const page of pages) {
            for (const block of page.blocks || []) {
              if (block.video?.video_list) {
                videoList = block.video.video_list;
                break;
              }
            }
          }
        }

        if (videoList) {
          for (const [key, v] of Object.entries(videoList)) {
            if (v && v.url) {
              downloads.push({
                quality: `${v.width || 720}x${v.height || 1280}`,
                format: v.url.includes(".mp4") ? "mp4" : "m3u8",
                url: v.url,
              });
            }
          }
        }

        // Check images
        if (pinData.images) {
          const img =
            pinData.images.orig ||
            pinData.images["736x"] ||
            Object.values(pinData.images).pop();
          if (img && img.url) {
            downloads.push({
              quality: `${img.width || 0}x${img.height || 0}`,
              format: "jpg",
              url: img.url,
            });
          }
        }

        if (downloads.length > 0) {
          return {
            title,
            thumbnail: downloads[0].url,
            downloads,
          };
        }
      }
    } catch (e) {
      // Continue to next fallback
    }
  }

  // 2. Try fetching the Pinterest page directly and parsing JSON / video tags
  try {
    const pageResp = await axios.get(url, {
      headers: {
        "User-Agent":
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        Accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      },
      timeout: 8000,
    });

    const html = pageResp.data;
    // Video files live on v1.pinimg.com (older pins: v.pinimg.com)
    const mp4Match = html.match(/https:\/\/v\d*\.pinimg\.com\/videos\/[^\s"'\\]+?\.mp4/);
    const m3u8Match = html.match(/https:\/\/v\d*\.pinimg\.com\/videos\/[^\s"'\\]+?\.m3u8/);
    const videoUrl = mp4Match ? mp4Match[0] : (m3u8Match ? m3u8Match[0] : null);

    const titleMatch = html.match(/<meta property="og:title" content="([^"]+)"/);
    const title = titleMatch ? titleMatch[1] : "";

    if (videoUrl) {
      return {
        title,
        downloads: [
          {
            quality: "HD",
            format: videoUrl.includes(".mp4") ? "mp4" : "m3u8",
            url: videoUrl,
          },
        ],
      };
    }
  } catch (e) {
    // Continue
  }

  throw new Error("Failed to extract Pinterest media.");
}

module.exports = { fetchPinterestMedia };
