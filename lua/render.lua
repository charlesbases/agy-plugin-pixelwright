local runtime = dofile(app.params.library)
local request = runtime.input
local config = request.config

-- 每次从空白图像机械展开冻结 RLE，不从已有画面推导像素。
local function paint_plan(plan)
  local image = runtime.blank(config.width, config.height)
  for row_index, row in ipairs(plan.rows) do
    local x = 0
    for _, run in ipairs(row) do
      local rgba = config.palette[run[2]]
      local pixel = app.pixelColor.rgba(rgba[1], rgba[2], rgba[3], rgba[4])
      for offset = 0, run[1] - 1 do
        image:drawPixel(x + offset, row_index - 1, pixel)
      end
      x = x + run[1]
    end
    assert(x == config.width, "Incomplete RLE row")
  end
  return image
end

local function configure_layer(sprite, layer, plan, image)
  layer.name = plan.id
  layer.opacity = 255
  layer.blendMode = BlendMode.NORMAL
  layer.isVisible = true
  local cel = layer:cel(1)
  if cel then
    cel.image = image
    cel.position = Point(0, 0)
  else
    cel = sprite:newCel(layer, 1, image, Point(0, 0))
  end
  cel.opacity = 255
  cel.zIndex = 0
end

local sprite
if request.plans then
  -- 调色板修订：用新色板按冻结顺序重绘所有已接受图层。
  assert(#request.plans >= 1, "Empty plans list")
  sprite = Sprite(config.width, config.height, ColorMode.RGB)
  local layer_ids = {}
  for index, plan in ipairs(request.plans) do
    local layer = index == 1 and sprite.layers[1] or sprite:newLayer()
    local image = paint_plan(plan)
    configure_layer(sprite, layer, plan, image)
    table.insert(layer_ids, plan.id)
  end
  sprite:saveAs(request.job .. "/candidate.aseprite")
  local composition = runtime.blank(sprite.width, sprite.height)
  composition:drawSprite(sprite, 1)
  composition:saveAs(request.job .. "/composite.png")
  sprite:close()
  runtime.finish({layer_ids=layer_ids})
else
  local plan = request.plan
  local layer
  if request.source then
    sprite = runtime.open_source()
    for _, existing in ipairs(sprite.layers) do
      if existing.name == plan.id then layer = existing end
    end
    if not layer then layer = sprite:newLayer() end
  else
    sprite = Sprite(config.width, config.height, ColorMode.RGB)
    layer = sprite.layers[1]
  end
  assert(sprite.width == config.width and sprite.height == config.height, "Canvas changed")
  local image = paint_plan(plan)
  configure_layer(sprite, layer, plan, image)
  sprite:saveAs(request.job .. "/candidate.aseprite")
  image:saveAs(request.job .. "/layer.png")
  local composition = runtime.blank(sprite.width, sprite.height)
  composition:drawSprite(sprite, 1)
  composition:saveAs(request.job .. "/composite.png")
  sprite:close()
  runtime.finish({layer_id=plan.id})
end
